"""Immutable navigation admission and union support in saved-findings reads."""
from dataclasses import dataclass
from types import MappingProxyType

from app.analytics.errors import ProjectionUnavailable
from app.nlp.navigation import CategoryNavigationDescriptor, navigation_identity, profile_bindings
from app.nlp.profiles import canonical_bytes


def _binding(presentation, bindings):
    return (canonical_bytes(presentation), tuple(canonical_bytes(binding) for binding in bindings))


@dataclass(frozen=True, init=False)
class NavigationRegistry:
    _entries: object
    _active: object

    def __init__(self, descriptors=(), *, active_sha256=None):
        entries, versions = {}, {}
        for descriptor in descriptors:
            if not isinstance(descriptor, CategoryNavigationDescriptor):
                raise ValueError('navigation descriptor required')
            # Revalidate even a caller-created unchecked model before admission.
            descriptor = CategoryNavigationDescriptor.model_validate_json(canonical_bytes(descriptor))
            identity = navigation_identity(descriptor)
            version = (identity.policy_id, identity.revision)
            if version in versions and versions[version] != identity.sha256:
                raise ValueError('navigation version changed')
            if identity.sha256 in entries:
                raise ValueError('duplicate navigation descriptor')
            versions[version] = identity.sha256
            entries[identity.sha256] = descriptor
            if len(entries) > 32:
                raise ValueError('navigation registry limit')
        selected = tuple(entries) if active_sha256 is None else tuple(active_sha256)
        if len(set(selected)) != len(selected) or any(key not in entries for key in selected):
            raise ValueError('navigation active identity invalid')
        active = {}
        for key in selected:
            descriptor = entries[key]
            binding = _binding(descriptor.source_presentation, descriptor.bindings)
            if binding in active:
                raise ValueError('competing active navigation')
            active[binding] = key
        object.__setattr__(self, '_entries', MappingProxyType(entries))
        object.__setattr__(self, '_active', MappingProxyType(active))

    def resolve(self, profile, expected_sha256=None):
        binding = _binding(profile.presentation, profile_bindings(profile))
        if expected_sha256 is None:
            key = self._active.get(binding)
            return self._entries.get(key)
        key = expected_sha256.removeprefix('sha256:')
        descriptor = self._entries.get(key)
        if descriptor is None or _binding(descriptor.source_presentation, descriptor.bindings) != binding:
            raise ProjectionUnavailable(availability='building')
        return descriptor
