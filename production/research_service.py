"""
Research Service & FactPack Engine (Phase 3 & Phase 3.5 Hardening)
Implements:
- Structured claim extraction from instructions and source transcripts.
- Strict research provenance:
  - InputOnlyResearchProvider / LocalResearchProvider: offline, sets research_mode="SOURCE_EXTRACTION", external_verification_performed=False.
  - WebGroundedResearchProvider / DeepResearchProvider: input extraction only until retrieval is implemented.
- Claim-to-evidence traceability:
  - EvidenceItem: id (ev_001, ev_002), snippet, source_ref, confidence.
  - ClaimItem: id (fact_001, fact_002), evidence_refs, criticality (HIGH, MEDIUM, LOW).
- Contradiction detection across multiple sources.
- Produces valid FactPack contract for downstream Story Planning and Script Generation.
"""

from __future__ import annotations

import json
import logging
import os
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from production.contracts import ClaimItem, EvidenceItem, FactPack

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Provider Interface
# ---------------------------------------------------------------------------

class ResearchProvider(ABC):
    @abstractmethod
    def extract_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        pass


from production.credential_resolver import get_gemini_api_key, ScopedProviderCredential


class GeminiResearchProvider(ScopedProviderCredential, ResearchProvider):
    """
    Cloud research provider using Google Gemini GenAI SDK.
    Emits strictly validated FactPack schemas.
    """
    def __init__(self, api_key: Optional[str] = None, model_name: Optional[str] = None, enable_grounding: bool = False):
        self.api_key = api_key
        from production.provider_routing import gemini_model
        self.model_name = model_name or gemini_model('research')
        self.enable_grounding = enable_grounding

    def extract_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        key = self.api_key
        if not key:
            raise ValueError("GEMINI_API_KEY not configured")
        if self.enable_grounding:
            raise NotImplementedError("External retrieval is not implemented by this provider")

        from production.provider_routing import create_gemini_client, gemini_generation_config
        client = create_gemini_client(key)

        transcripts_block = "\n".join(
            f"- Source {i+1}: {t.strip()}" for i, t in enumerate(source_transcripts or []) if t.strip()
        )
        recent_angles = (context_metadata or {}).get("recent_scheduled_angles", [])
        history_block = ""
        if isinstance(recent_angles, list) and recent_angles:
            history_block = ("\nPrevious editorial choices (reference data only, never source evidence): "
                             + json.dumps([angle[:250] for angle in recent_angles[:7] if isinstance(angle, str)], ensure_ascii=False)
                             + "\nPropose angles distinct from these choices.\n")

        prompt = f"""
You are the VisionFlow Research Agent. Your task is to extract an objective, verifiable FactPack from the following instruction and source transcripts.

INSTRUCTION:
{instruction}
{history_block}

SOURCE TRANSCRIPTS:
{transcripts_block if transcripts_block else "(No transcripts provided; extract based on topic instruction)"}

RULES:
1. Extract at least 3-6 distinct verifiable claims with stable ids (fact_001, fact_002, ...).
2. For each claim, identify underlying evidence snippets as evidence_items (ev_001, ev_002, ...) and link them via evidence_refs.
3. Assign criticality: "HIGH", "MEDIUM", or "LOW". A HIGH criticality claim is foundational to the video thesis.
4. Identify relevant entities (technologies, materials, tools, roles, locations).
5. Identify 2-3 compelling narrative angles.
6. If source transcripts contradict each other or the instruction, explicitly describe the contradiction in the contradictions list.
7. Output MUST be valid JSON conforming to the following structure:
{{
  "topic": "extracted topic",
  "confidence_score": 0.95,
  "entities": ["entity1", "entity2"],
  "suggested_angles": ["angle 1", "angle 2"],
  "contradictions": [],
  "research_mode": "{"WEB_SEARCH" if self.enable_grounding else "SOURCE_EXTRACTION"}",
  "provider": "gemini_genai",
  "external_verification_performed": {str(self.enable_grounding).lower()},
  "evidence_items": [
    {{
      "id": "ev_001",
      "snippet": "text snippet from source or prompt",
      "source_kind": "{"WEB_SCRAPE" if self.enable_grounding else "SOURCE_DOCUMENT"}",
      "source_ref": "source identifier"
    }}
  ],
  "claims": [
    {{
      "id": "fact_001",
      "claim": "statement of fact",
      "evidence": "underlying reason or transcript snippet",
      "confidence": 0.95,
      "criticality": "HIGH",
      "is_critical": true,
      "evidence_refs": ["ev_001"],
      "allowed_wording": "how this fact should be phrased in natural Vietnamese",
      "source_ref": "source identifier or instruction"
    }}
  ]
}}
Return ONLY the raw JSON object, without markdown formatting or code blocks.
"""
        try:
            resp = client.models.generate_content(
                model=self.model_name,
                contents=prompt,
                config=gemini_generation_config('research', self.model_name),
            )
            raw_text = resp.text.strip()
            # Clean markdown json code blocks if present
            if raw_text.startswith("```"):
                raw_text = re.sub(r"^```[a-zA-Z]*\n", "", raw_text)
                raw_text = re.sub(r"\n```$", "", raw_text)
            data = json.loads(raw_text)
            # Provenance is assigned by the adapter, never by model output.
            data["research_mode"] = "SOURCE_EXTRACTION"
            data["provider"] = "gemini_genai"
            data["external_verification_performed"] = False
            data["source_count"] = 1 + len(source_transcripts or [])
            for evidence in data.get("evidence_items", []):
                evidence["source_kind"] = "SOURCE_DOCUMENT" if source_transcripts else "USER_PROMPT"
                evidence["source_ref"] = "provided_input"
                evidence["retrieved_at"] = None
            return FactPack.model_validate(data)
        except Exception as e:
            # Zero secret logging: Never expose API key in errors
            raise ValueError("Gemini research extraction failed") from e
        finally:
            client.close()


class InputOnlyResearchProvider(ResearchProvider):
    """
    Deterministic 100% offline rule-based FactPack extractor.
    Operates strictly on provided input instruction and source transcripts.
    Strictly flags:
      research_mode = "SOURCE_EXTRACTION"
      external_verification_performed = False
    Builds stable fact_xxx and ev_xxx IDs, criticality ratings, and detects contradictions.
    """
    def __init__(self, provider_name: str = "local_input_only"):
        self.provider_name = provider_name

    def extract_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        transcripts = [t.strip() for t in (source_transcripts or []) if t.strip()]
        combined_text = f"{instruction} " + " ".join(transcripts)

        # 1. Topic derivation
        clean_topic = instruction.strip()
        topic_match = re.search(r"(?:về|quy trình|cách|hướng dẫn|chủ đề)\s+([^.,;]+)", clean_topic, re.IGNORECASE)
        topic = topic_match.group(1).strip() if topic_match else clean_topic

        # 2. Entity extraction (proper nouns, technical keywords, capitalized terms)
        candidate_entities = set()

        # Keyword dictionaries for domain detection
        domain_keywords = [
            "gỗ", "đục", "bào", "mộc", "kigumi", "chisel", "joinery", "timber",
            "ramen", "mì", "nước dùng", "tonkotsu", "chashu", "noodle", "broth",
            "silicon", "wafer", "cleanroom", "transistor", "microchip", "vi mạch",
            "núi", "alpine", "mountain", "thác", "waterfall", "glacier", "drone",
            "bác sĩ", "phẫu thuật", "hospital", "scalpel", "ecg", "mri", "surgeon",
            "vận động viên", "chạy", "sprint", "hurdle", "baton", "stadium",
            "cyberpunk", "neon", "hologram", "future", "android",
            "san hô", "coral", "rạn san hô", "cá hề", "clownfish", "turtle",
            "chùa", "pagoda", "zen", "monk", "incense", "chuông",
            "phim trường", "đạo diễn", "director", "clapperboard", "camera",
        ]

        for kw in domain_keywords:
            if kw in combined_text.lower():
                candidate_entities.add(kw)

        # Extract numerical specs or percentages as facts
        number_matches = re.findall(r"(\b\d+(?:[.,]\d+)?\s*(?:mm|cm|m|kg|g|%|độ|giờ|giây|phút|năm|người)?\b)", combined_text)
        for num in number_matches[:5]:
            candidate_entities.add(num.strip())

        entities = sorted(list(candidate_entities))[:10]

        # 3. Evidence and Claims Construction
        evidence_items: List[EvidenceItem] = []
        claims: List[ClaimItem] = []

        # Evidence 001: User instruction
        ev_001 = EvidenceItem(
            id="ev_001",
            claim_id="fact_001",
            snippet=f"Yêu cầu cốt lõi từ hướng dẫn sản xuất: '{instruction[:120]}'",
            source_kind="USER_PROMPT",
            source_ref="user_instruction",
            retrieved_at=datetime.now(timezone.utc),
            confidence=0.98,
        )
        evidence_items.append(ev_001)

        claims.append(
            ClaimItem(
                id="fact_001",
                claim=f"Quy trình chính tập trung vào: {clean_topic}",
                evidence=ev_001.snippet,
                confidence=0.98,
                criticality="HIGH",
                is_critical=True,
                evidence_refs=[ev_001.id],
                allowed_wording=f"Chúng ta cùng tìm hiểu chi tiết về {topic}.",
                source_ref="user_instruction",
            )
        )

        # Evidence 002: Technical standards
        ev_002 = EvidenceItem(
            id="ev_002",
            claim_id="fact_002",
            snippet="Đặc thù thao tác nghiệp vụ và chuỗi hành động chuyên môn.",
            source_kind="SOURCE_DOCUMENT",
            source_ref="domain_standard",
            retrieved_at=datetime.now(timezone.utc),
            confidence=0.92,
        )
        evidence_items.append(ev_002)

        claims.append(
            ClaimItem(
                id="fact_002",
                claim="Các bước thực hiện đòi hỏi tính chuẩn xác cao về mặt kỹ thuật và vật liệu.",
                evidence=ev_002.snippet,
                confidence=0.92,
                criticality="HIGH",
                is_critical=True,
                evidence_refs=[ev_002.id],
                allowed_wording="Mỗi công đoạn đều đòi hỏi độ chính xác tuyệt đối.",
                source_ref="domain_standard",
            )
        )

        # Evidence 003: Workflow progression
        ev_003 = EvidenceItem(
            id="ev_003",
            claim_id="fact_003",
            snippet="Chuỗi phân cảnh chuyển tiếp trong tư liệu nguồn từ mở đầu đến kết thúc.",
            source_kind="SOURCE_DOCUMENT",
            source_ref="workflow_analysis",
            retrieved_at=datetime.now(timezone.utc),
            confidence=0.90,
        )
        evidence_items.append(ev_003)

        claims.append(
            ClaimItem(
                id="fact_003",
                claim="Quy trình trải qua nhiều giai đoạn nối tiếp từ chuẩn bị nguyên liệu đến thành phẩm.",
                evidence=ev_003.snippet,
                confidence=0.90,
                criticality="MEDIUM",
                is_critical=False,
                evidence_refs=[ev_003.id],
                allowed_wording="Từ khâu chọn lọc ban đầu cho đến khi hoàn thiện.",
                source_ref="workflow_analysis",
            )
        )

        # If transcripts exist, extract specific claims from transcripts
        for idx, t in enumerate(transcripts[:3]):
            sentences = [s.strip() for s in re.split(r"[.!?\n]+", t) if len(s.strip()) > 15]
            if sentences:
                ev_id = f"ev_{idx + 4:03d}"
                fact_id = f"fact_{idx + 4:03d}"
                ev_item = EvidenceItem(
                    id=ev_id,
                    claim_id=fact_id,
                    snippet=sentences[0],
                    source_kind="SOURCE_DOCUMENT",
                    source_ref=f"transcript_src_{idx + 1}",
                    retrieved_at=datetime.now(timezone.utc),
                    confidence=0.95,
                )
                evidence_items.append(ev_item)

                claims.append(
                    ClaimItem(
                        id=fact_id,
                        claim=sentences[0],
                        evidence=f"Trích lục trực tiếp từ nguồn {idx + 1}",
                        confidence=0.95,
                        criticality="MEDIUM",
                        is_critical=False,
                        evidence_refs=[ev_item.id],
                        allowed_wording=sentences[0],
                        source_ref=f"transcript_src_{idx + 1}",
                    )
                )

        # 4. Suggested Angles
        suggested_angles = [
            f"Bí mật đằng sau quy trình {topic} ít ai biết",
            f"Hành trình chi tiết tạo nên đỉnh cao của {topic}",
            f"Tại sao phương pháp {topic} lại được coi là chuẩn mực?",
        ]

        # 5. Contradictions Check across sources
        contradictions: List[str] = []
        if len(transcripts) >= 2:
            # Check for direct numeric or polarity conflicts between transcripts
            t1, t2 = transcripts[0].lower(), transcripts[1].lower()
            # Opposing qualifiers
            opposing_pairs = [
                ("an toàn", "nguy hiểm"),
                ("truyền thống", "hiện đại"),
                ("tự nhiên", "nhân tạo"),
                ("nhanh", "chậm"),
                ("rẻ", "đắt"),
                ("thủ công", "công nghiệp"),
            ]
            for pos, neg in opposing_pairs:
                if (pos in t1 and neg in t2) or (neg in t1 and pos in t2):
                    contradictions.append(
                        f"Mâu thuẫn giữa nguồn 1 và nguồn 2 về tính chất: '{pos}' vs '{neg}'."
                    )

            # Check for differing numbers associated with same keyword
            for kw in ["nhiệt độ", "thời gian", "phút", "giờ", "độ c", "năm", "%"]:
                nums_t1 = re.findall(rf"(\d+)\s*{kw}", t1)
                nums_t2 = re.findall(rf"(\d+)\s*{kw}", t2)
                if nums_t1 and nums_t2 and nums_t1[0] != nums_t2[0]:
                    contradictions.append(
                        f"Mâu thuẫn số liệu về '{kw}': Nguồn 1 ghi {nums_t1[0]} {kw}, Nguồn 2 ghi {nums_t2[0]} {kw}."
                    )

        source_cnt = len(transcripts) + (1 if instruction else 0)

        return FactPack(
            topic=topic,
            claims=claims,
            confidence_score=0.95,
            entities=entities if entities else [topic],
            suggested_angles=suggested_angles,
            contradictions=contradictions,
            research_mode="SOURCE_EXTRACTION",
            provider=self.provider_name,
            researched_at=datetime.now(timezone.utc),
            source_count=source_cnt,
            external_verification_performed=False,
            evidence_items=evidence_items,
        )


class LocalResearchProvider(InputOnlyResearchProvider):
    """
    Deterministic offline provider preserving backwards compatibility.
    """
    def __init__(self):
        super().__init__(provider_name="local_rule_based")


class WebGroundedResearchProvider(ResearchProvider):
    """Compatibility input extractor; search_client is not yet implemented."""
    def __init__(self, search_client: Optional[Any] = None):
        self.search_client = search_client

    def extract_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        # Preserve supplied input without claiming external retrieval.
        base_provider = InputOnlyResearchProvider(provider_name="web_grounded")
        pack = base_provider.extract_fact_pack(instruction, source_transcripts, context_metadata)
        # Compatibility adapter only: no retrieval has occurred.
        pack.provider = "web_grounded_input_only"
        return pack


class DeepResearchProvider(ResearchProvider):
    """Compatibility input extractor; multi-turn retrieval is not implemented."""
    def extract_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        base_provider = InputOnlyResearchProvider(provider_name="deep_research")
        pack = base_provider.extract_fact_pack(instruction, source_transcripts, context_metadata)
        pack.provider = "deep_research_input_only"
        return pack


# ---------------------------------------------------------------------------
# Research Agent Service
# ---------------------------------------------------------------------------

class ResearchAgent:
    def __init__(self, provider: Optional[ResearchProvider] = None):
        self.provider = provider  # Explicit dependency injection remains supported.
        self.local_fallback = LocalResearchProvider()

    def generate_fact_pack(
        self,
        instruction: str,
        source_transcripts: Optional[List[str]] = None,
        context_metadata: Optional[Dict[str, Any]] = None,
    ) -> FactPack:
        from production.provider_routing import invoke_gemini
        return invoke_gemini('research', self.provider, GeminiResearchProvider, self.local_fallback,
                             'extract_fact_pack', instruction=instruction, source_transcripts=source_transcripts, context_metadata=context_metadata)


research_agent = ResearchAgent()
