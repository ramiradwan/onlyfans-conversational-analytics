import { extensionFixtureDescriptors } from './static-fixture-matrix.mjs';
import { surfaceDocument, surfaceBundle } from '../../extension/qualification/surface-fixtures.mjs';
import { onboardingStaticFixtures } from './onboarding-static-fixtures.mjs';

export async function staticFixtures() {
  const fixtures = [];
  for (const { name, state: input, widths } of extensionFixtureDescriptors()) {
    const state = ['software_activation', 'software_activation_ready'].includes(name) ? { ...input, fullIntent: true } : input;
    fixtures.push({ surface: state.surface, name, state,
      html: await surfaceDocument(state), script: await surfaceBundle(state.surface),
      widths });
  }
  fixtures.push(...await onboardingStaticFixtures());
  return fixtures;
}
