"""Tenant checks shared by ingest, retrieval and HTTP media access.

The adapters are resolved at call time so long-lived services do not retain a
repository from another execution/configuration. Unassigned legacy records are
visible only to unscoped internal migration/test code, never a scoped request.
"""
from production.tenant_scope import current_scope, owns


class ScopedSources:
    def __init__(self, raw):
        self.raw = raw

    @staticmethod
    def visible(source):
        return source if source and owns(source.metadata_json.get('organization_id')) else None

    def save(self, source):
        scope = current_scope()
        if scope:
            existing = self.raw().get(source.id)
            if existing and not self.visible(existing):
                raise PermissionError('Source belongs to another organization or is unassigned')
            source = source.model_copy(deep=True)
            source.metadata_json['organization_id'] = scope.organization_id
        return self.raw().save(source)

    def get(self, source_id):
        return self.visible(self.raw().get(source_id))

    def get_by_fingerprint(self, fingerprint):
        return self.visible(self.raw().get_by_fingerprint(fingerprint))

    def get_by_fast_fingerprint(self, fingerprint):
        return self.visible(self.raw().get_by_fast_fingerprint(fingerprint))

    def list_all(self, limit=50):
        return [s for s in self.raw().list_all(limit) if self.visible(s)]

    def delete(self, source_id):
        return self.raw().delete(source_id) if self.get(source_id) else False


class ScopedScenes:
    def __init__(self, raw, sources):
        self.raw, self.sources = raw, sources

    def visible(self, scene):
        return scene if scene and (current_scope() is None or self.sources.get(scene.source_id)) else None

    def save(self, scene):
        if current_scope() and not self.sources.get(scene.source_id):
            raise PermissionError('Scene source is not owned by this organization')
        existing = self.raw().get(scene.id)
        if existing and not self.visible(existing):
            raise PermissionError('Scene ownership cannot be changed')
        return self.raw().save(scene)

    def save_batch(self, scenes):
        return [self.save(scene) for scene in scenes]

    def get(self, scene_id):
        return self.visible(self.raw().get(scene_id))

    def list_by_source(self, source_id):
        if current_scope() and not self.sources.get(source_id):
            return []
        return [s for s in self.raw().list_by_source(source_id) if self.visible(s)]

    def get_by_fingerprint(self, fingerprint):
        return self.visible(self.raw().get_by_fingerprint(fingerprint))

    def get_scenes_with_visual_fingerprint(self):
        return [(sid, fp) for sid, fp in self.raw().get_scenes_with_visual_fingerprint() if self.get(sid)]

    def list_candidates(self, filters, limit=100):
        return [s for s in self.raw().list_candidates(filters, limit) if self.visible(s)]


class ScopedEmbeddings:
    def __init__(self, raw, scenes):
        self.raw, self.scenes = raw, scenes

    def save_embedding(self, scene_id, *args, **kwargs):
        if current_scope() and not self.scenes.get(scene_id):
            raise PermissionError('Embedding scene is not owned by this organization')
        return self.raw().save_embedding(scene_id, *args, **kwargs)

    def get_embedding(self, scene_id, *args, **kwargs):
        if current_scope() and not self.scenes.get(scene_id):
            return None
        return self.raw().get_embedding(scene_id, *args, **kwargs)

    def list_all_embeddings(self, *args, **kwargs):
        rows = self.raw().list_all_embeddings(*args, **kwargs)
        return {sid: value for sid, value in rows.items() if current_scope() is None or self.scenes.get(sid)}

    def search_similar(self, query_vector, provider, model, dimensions, embedding_version='v1', candidate_scene_ids=None, limit=50):
        if current_scope():
            ids = candidate_scene_ids if candidate_scene_ids is not None else self.list_all_embeddings(
                provider=provider, model=model, dimensions=dimensions, embedding_version=embedding_version).keys()
            candidate_scene_ids = [sid for sid in ids if self.scenes.get(sid)]
            if not candidate_scene_ids:
                return []
        return self.raw().search_similar(query_vector, provider, model, dimensions, embedding_version,
                                         candidate_scene_ids=candidate_scene_ids, limit=limit)
