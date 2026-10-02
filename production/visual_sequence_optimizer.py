"""Bounded whole-video candidate selection for Asset Resolver V2.

The optimizer only selects internal normalized candidates. It does not mutate
editorial content or add fields to the renderer/public contracts.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from math import sqrt
from typing import TYPE_CHECKING, Sequence

from production.contracts import VisualIntent
from production.license_gate import LicenseDecision

if TYPE_CHECKING:
    from production.stock_pipeline import NormalizedAssetCandidate


@dataclass(frozen=True)
class SequenceOptimizerConfig:
    version_id: str = "asset-resolver-v2-phase4-v1"
    beam_width: int = 24
    candidates_per_shot: int = 8
    near_duplicate_distance: int = 6
    evidence_priority: float = 0.22
    authority_adjustment: float = 0.06
    entity_adjustment: float = 0.04
    action_adjustment: float = 0.03
    era_adjustment: float = 0.02
    visual_role_adjustment: float = 0.03
    shot_type_adjustment: float = 0.03
    camera_motion_adjustment: float = 0.02
    near_duplicate_penalty: float = 0.35
    semantic_repetition_penalty: float = 0.12
    creator_repetition_penalty: float = 0.05
    provider_concentration_penalty: float = 0.03
    repetitive_role_penalty: float = 0.18
    progression_adjustment: float = 0.06
    intentional_callback_adjustment: float = 0.10


@dataclass
class _BeamState:
    selected: list[NormalizedAssetCandidate | None] = field(default_factory=list)
    score: float = 0.0


class VisualSequenceOptimizer:
    """Optimize the candidate sequence while preserving explainable scores."""

    def __init__(self, config: SequenceOptimizerConfig | None = None):
        self.config = config or SequenceOptimizerConfig()

    def optimize(
        self,
        candidate_groups: Sequence[Sequence[NormalizedAssetCandidate]],
        intents: Sequence[VisualIntent] | None = None,
        *,
        channel_profile_id: str = "",
        enforce_rights: bool = True,
    ) -> list[NormalizedAssetCandidate | None]:
        intent_list = list(intents or [])
        beams = [_BeamState()]
        for index, raw_group in enumerate(candidate_groups):
            intent = intent_list[index] if index < len(intent_list) else None
            group = sorted(raw_group, key=lambda item: item.final_score, reverse=True)[: self.config.candidates_per_shot]
            expanded: list[_BeamState] = []
            for beam in beams:
                eligible = [
                    item for item in group
                    if self._hard_eligible(item, intent, beam.selected, index, len(candidate_groups), enforce_rights)
                ]
                if not eligible:
                    expanded.append(_BeamState([*beam.selected, None], beam.score - 1.0))
                    continue
                for item in eligible:
                    components = self._score_components(
                        item, intent, beam.selected, index, len(candidate_groups), channel_profile_id,
                    )
                    expanded.append(_BeamState([*beam.selected, item], beam.score + sum(components.values())))
            beams = sorted(expanded, key=lambda state: state.score, reverse=True)[: self.config.beam_width]

        winner = beams[0].selected if beams else [None] * len(candidate_groups)
        self._record_diagnostics(winner, intent_list, channel_profile_id)
        return winner

    def _hard_eligible(
        self,
        item: NormalizedAssetCandidate,
        intent: VisualIntent | None,
        selected: Sequence[NormalizedAssetCandidate | None],
        index: int,
        shot_count: int,
        enforce_rights: bool,
    ) -> bool:
        if enforce_rights and item.license_decision != LicenseDecision.ALLOW:
            return False
        verification = item.verification_result or {}
        confidence = float(verification.get("confidence") or 0.0)
        if confidence >= 0.7 and (
            verification.get("entity_match") is False
            or verification.get("era_conflict") is True
            or verification.get("modern_object_conflict") is True
        ):
            return False
        if intent and intent.visual_role.lower() in {"document", "evidence"}:
            risk = getattr(item.misleading_evidence_risk, "value", item.misleading_evidence_risk)
            if str(risk).lower() == "high":
                return False
        identity = (item.provider, item.provider_asset_id)
        if any(old and (old.provider, old.provider_asset_id) == identity for old in selected):
            return self._is_callback_candidate(item, selected, intent, index, shot_count)
        return True

    def _score_components(
        self,
        item: NormalizedAssetCandidate,
        intent: VisualIntent | None,
        selected: Sequence[NormalizedAssetCandidate | None],
        index: int,
        shot_count: int,
        channel_profile_id: str,
    ) -> dict[str, float]:
        from production.stock_pipeline import EvidenceAuthority, EvidenceStatus, candidate_hash_distance

        previous = [old for old in selected if old]
        real_evidence = item.evidence_status == EvidenceStatus.REAL_EVIDENCE
        authority = item.evidence_authority in {
            EvidenceAuthority.PRIMARY_SOURCE, EvidenceAuthority.AUTHORITATIVE_ARCHIVE,
        }
        near_duplicate = any(candidate_hash_distance(item, old) <= self.config.near_duplicate_distance for old in previous)
        creator_repeat = bool(item.creator and any(old.creator == item.creator for old in previous))
        provider_repeat = bool(previous and any(old.provider == item.provider for old in previous[-2:]))
        semantic_repeat = any(self._embedding_similarity(item.embedding, old.embedding) >= 0.94 for old in previous)
        triple_role_repeat = self._three_similar_roles(item, intent, selected)
        callback = self._is_callback_candidate(item, selected, intent, index, shot_count)
        progression = self._progression_bonus(item, intent, selected)
        yuubin_grammar = progression if channel_profile_id == "goc_chiem_nghiem_yuubin" else 0.0
        verification = item.verification_result or {}
        metadata = item.metadata_text.lower()
        entity_adjustment = self.config.entity_adjustment if verification.get("entity_match") is True else 0.0
        action_adjustment = self.config.action_adjustment if verification.get("action_match") is True else 0.0
        era_adjustment = self.config.era_adjustment if verification and not verification.get("era_conflict") else 0.0
        role_adjustment = self.config.visual_role_adjustment if intent and intent.visual_role.lower() in metadata else 0.0
        shot_adjustment = self.config.shot_type_adjustment if intent and any(
            preference.lower().replace("_", " ") in metadata
            for preference in intent.shot_preferences
        ) else 0.0
        motion_adjustment = self.config.camera_motion_adjustment if intent and intent.motion_preference.lower() in metadata else 0.0
        return {
            "local_relevance": float(item.final_score),
            "evidence_priority": self.config.evidence_priority if real_evidence else 0.0,
            "authority_adjustment": self.config.authority_adjustment if authority else 0.0,
            "entity_correctness_adjustment": entity_adjustment,
            "action_correctness_adjustment": action_adjustment,
            "era_correctness_adjustment": era_adjustment,
            "visual_role_adjustment": role_adjustment,
            "shot_type_adjustment": shot_adjustment,
            "camera_motion_adjustment": motion_adjustment,
            "near_duplicate_penalty": 0.0 if callback else (-self.config.near_duplicate_penalty if near_duplicate else 0.0),
            "semantic_repetition_penalty": 0.0 if callback else (-self.config.semantic_repetition_penalty if semantic_repeat else 0.0),
            "creator_repetition_penalty": -self.config.creator_repetition_penalty if creator_repeat else 0.0,
            "provider_concentration_penalty": -self.config.provider_concentration_penalty if provider_repeat else 0.0,
            "repetitive_role_penalty": -self.config.repetitive_role_penalty if triple_role_repeat else 0.0,
            "progression_adjustment": progression,
            "yuubin_grammar_adjustment": yuubin_grammar,
            "intentional_callback_adjustment": self.config.intentional_callback_adjustment if callback else 0.0,
        }

    def _record_diagnostics(
        self,
        selected: Sequence[NormalizedAssetCandidate | None],
        intents: Sequence[VisualIntent],
        channel_profile_id: str,
    ) -> None:
        prefix: list[NormalizedAssetCandidate | None] = []
        for index, item in enumerate(selected):
            if item is None:
                prefix.append(None)
                continue
            intent = intents[index] if index < len(intents) else None
            components = self._score_components(item, intent, prefix, index, len(selected), channel_profile_id)
            local = components["local_relevance"]
            global_adjustment = sum(components.values()) - local
            item.duplicate_penalty = abs(
                components["near_duplicate_penalty"] + components["semantic_repetition_penalty"]
            )
            item.decision_trace["global_sequence"] = {
                "optimizer": "BOUNDED_BEAM_SEARCH_V1",
                "ranking_config_version": self.config.version_id,
                "local_relevance": round(local, 6),
                "global_sequence_adjustment": round(global_adjustment, 6),
                "components": {name: round(value, 6) for name, value in components.items()},
                "final_sequence_score": round(sum(components.values()), 6),
                "rationale": [name for name, value in components.items() if name != "local_relevance" and value],
            }
            prefix.append(item)

    @staticmethod
    def _embedding_similarity(left: Sequence[float] | None, right: Sequence[float] | None) -> float:
        if not left or not right or len(left) != len(right):
            return 0.0
        denominator = sqrt(sum(value * value for value in left)) * sqrt(sum(value * value for value in right))
        return sum(a * b for a, b in zip(left, right)) / denominator if denominator else 0.0

    @staticmethod
    def _is_intentional_callback(intent: VisualIntent | None, index: int, shot_count: int) -> bool:
        if intent is None or index != shot_count - 1:
            return False
        markers = " ".join([intent.description, *intent.must_show, *intent.fact_refs]).lower()
        return "object_callback" in markers or "object callback" in markers

    def _is_callback_candidate(
        self,
        item: NormalizedAssetCandidate,
        selected: Sequence[NormalizedAssetCandidate | None],
        intent: VisualIntent | None,
        index: int,
        shot_count: int,
    ) -> bool:
        opening = selected[0] if selected else None
        return bool(
            opening
            and self._is_intentional_callback(intent, index, shot_count)
            and (item.provider, item.provider_asset_id) == (opening.provider, opening.provider_asset_id)
        )

    @staticmethod
    def _role(intent: VisualIntent | None, item: NormalizedAssetCandidate | None = None) -> str:
        role = (intent.visual_role if intent else "").lower()
        text = (item.metadata_text if item else "").lower()
        if any(token in text for token in ("close-up", "close up", "detail", "macro")):
            return "detail"
        if any(token in text for token in ("wide", "establishing", "location", "site")):
            return "establishing"
        if any(token in text for token in ("process", "reconstruction", "working", "excavat")):
            return "process"
        if any(token in text for token in ("generic", "portrait")):
            return "generic"
        return role or "unspecified"

    def _three_similar_roles(
        self,
        item: NormalizedAssetCandidate,
        intent: VisualIntent | None,
        selected: Sequence[NormalizedAssetCandidate | None],
    ) -> bool:
        if len(selected) < 2 or not selected[-1] or not selected[-2]:
            return False
        current = self._role(intent, item)
        return current == self._role(None, selected[-1]) == self._role(None, selected[-2])

    def _progression_bonus(
        self,
        item: NormalizedAssetCandidate,
        intent: VisualIntent | None,
        selected: Sequence[NormalizedAssetCandidate | None],
    ) -> float:
        if not selected or selected[-1] is None:
            return 0.0
        previous = self._role(None, selected[-1])
        current = self._role(intent, item)
        preferred = {
            ("establishing", "detail"), ("establishing", "evidence"),
            ("detail", "process"), ("evidence", "process"),
            ("process", "detail"), ("process", "evidence"),
        }
        return self.config.progression_adjustment if (previous, current) in preferred else 0.0


def optimize_visual_sequence(
    candidate_groups: Sequence[Sequence[NormalizedAssetCandidate]],
    intents: Sequence[VisualIntent] | None = None,
    *,
    channel_profile_id: str = "",
    enforce_rights: bool = True,
) -> list[NormalizedAssetCandidate | None]:
    return VisualSequenceOptimizer().optimize(
        candidate_groups, intents, channel_profile_id=channel_profile_id, enforce_rights=enforce_rights,
    )
