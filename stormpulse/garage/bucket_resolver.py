"""Resolve a Garage S3 access-log line's ``(key_id, name)`` to a bucket id.

``name`` is a key-local or global alias, and two buckets of one account may
share a display name, so it alone cannot attribute a write. This freezes the
mapping already in GarageState; the log loop rebuilds it per tick. It lives in
garage because the logging layer may not import garage: the agent layer hands
logging a plain ``(key_id, name) -> str`` callable.
"""

from __future__ import annotations

from stormpulse.garage.state import GarageState


class BucketIdResolver:
    """Frozen ``(key_id, name) -> bucket_id`` lookup built from one GarageState.

    ``_key_scoped`` (``(key_id, local_alias)``) is checked first: a key's local
    alias is private to it, so it names an S3-created bucket exactly.
    ``_global_alias`` is the fallback for dashboard-provisioned buckets, whose
    owning key holds no local alias; global aliases are cluster-unique.
    """

    __slots__ = ("_key_scoped", "_global_alias")

    def __init__(
        self,
        key_scoped: dict[tuple[str, str], str],
        global_alias: dict[str, str],
    ) -> None:
        self._key_scoped = key_scoped
        self._global_alias = global_alias

    @classmethod
    def from_state(cls, state: GarageState | None) -> BucketIdResolver:
        """Build a resolver from a GarageState snapshot (or an empty one).

        ``None`` (Garage not live, or no state collected yet) yields an empty
        resolver: every lookup returns ``''`` and the control plane falls back
        to key-anchoring.
        """
        key_scoped: dict[tuple[str, str], str] = {}
        global_alias: dict[str, str] = {}
        if state is not None:
            for bucket in state.buckets:
                if not bucket.id:
                    continue
                if bucket.alias:
                    global_alias[bucket.alias] = bucket.id
                for key in bucket.keys:
                    if not key.key_id:
                        continue
                    for local_alias in key.bucket_local_aliases:
                        if local_alias:
                            key_scoped[(key.key_id, local_alias)] = bucket.id
        return cls(key_scoped, global_alias)

    def resolve(self, key_id: str, name: str) -> str:
        """Return the bucket id for ``(key_id, name)``, or ``''`` when unresolved.

        Key-scoped local aliases win over global aliases: they are the exact
        namespace the requesting key addressed. ``''`` means "not in the last
        state snapshot" (a brand-new bucket, or a non-bucket line such as an
        admin operation) and signals the control plane to fall back to key-anchoring.
        """
        if not name:
            return ""
        scoped = self._key_scoped.get((key_id, name))
        if scoped:
            return scoped
        return self._global_alias.get(name, "")

    def __call__(self, key_id: str, name: str) -> str:
        return self.resolve(key_id, name)
