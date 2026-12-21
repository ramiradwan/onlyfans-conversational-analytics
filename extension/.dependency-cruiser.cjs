/** @type {import('dependency-cruiser').IConfiguration} */
module.exports = {
  forbidden: [
    {
      name: 'extension-contracts-are-independent',
      severity: 'error',
      from: { path: '^(?:extension/)?contracts/' },
      to: { pathNot: '^(?:(?:extension/)?contracts/|(?:\\.\\./)?shared/browser-tasks/wire\\.mts$)' },
    },
    {
      name: 'extension-pages-use-message-contracts',
      severity: 'error',
      from: { path: '^(?:extension/)?(?:ui/|setup\\.m?[jt]s|options\\.m?[jt]s)' },
      to: { path: '^(?:extension/)?runtime/(?:consent-controller|legal-activation-controller|document-observer|onboarding-entry)\\.m?[jt]s$' },
    },
    {
      name: 'extension-ui-does-not-import-bridge',
      comment: 'Extension pages consume generated visual assets, not Bridge runtime code.',
      severity: 'error',
      from: { path: '^(?:extension/)?(?:ui/|setup\\.m?[jt]s|options\\.m?[jt]s)' },
      to: { path: '(?:^|/)frontend/' },
    },
    {
      name: 'rule-agent-capture-isolation',
      comment:
        'Rule A: Capture modules must produce observations only and must not import transport implementations or runtime control implementations (consent-controller, legal-activation-controller, legal-consent-authorization).',
      severity: 'error',
      from: {
        path: '^(?:extension/)?capture/',
      },
      to: {
        path: [
          '^(?:extension/)?transport/',
          '^(?:extension/)?runtime/consent-controller\\.m?[jt]s$',
          '^(?:extension/)?runtime/legal-activation-controller\\.m?[jt]s$',
          '^(?:extension/)?runtime/legal-consent-authorization\\.m?[jt]s$',
        ],
      },
    },
    {
      name: 'rule-agent-protected-acyclic',
      comment:
        'Reject circular dependency paths through protected protocol, transport, or runtime modules. This rule enforces acyclicity; separate rules govern dependency direction.',
      severity: 'error',
      from: {},
      to: {
        circular: true,
        via: '^(?:extension/)?(?:contracts|protocol|transport|runtime)/',
      },
    },
  ],
  options: {
    doNotFollow: {
      path: 'node_modules',
    },
    exclude: {
      path: ['^tests/', '^test-fixtures/', '^dist/'],
    },
    moduleSystems: ['es6', 'cjs'],
  },
};
