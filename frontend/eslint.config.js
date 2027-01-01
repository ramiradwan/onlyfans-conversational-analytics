// eslint.config.js

import path from "node:path";

import js from "@eslint/js";
import globals from "globals";
import tsParser from "@typescript-eslint/parser";
import tsPlugin from "@typescript-eslint/eslint-plugin";
import reactPlugin from "eslint-plugin-react";
import jsxA11yPlugin from "eslint-plugin-jsx-a11y";
import importPlugin from "eslint-plugin-import";

// The program pushes its state, so a page doesn't ask for it again and again. These timers repeat for another reason.
const repeatedTimers = {
  "watchEngine.ts schedule": "The desktop shell runs this download, and it cannot tell the page.",
  "websocketService.ts scheduleReconnect": "Connects again after the connection was lost.",
  "websocketService.ts heard": "Ends a connection that went silent.",
  "analyticsStore.ts scheduleRefresh": "Collects the changes of a second into one read.",
  "OperatorInboxView.tsx loadPage": "Reads messages again after a failure or a change during the read.",
  "questionStore.ts page": "Discards expired results and renews the selected question.",
  "FailureDetails.tsx FailureDetails": "Counts down to the next read only while the details are open.",
  "CompanionPairingControls.tsx PairingAttemptControls": "Counts seconds down on the screen.",
  "useReportExpiry.ts checkExpiry": "Waits for an expiry that can be further away than one timer reaches.",
  "transportStore.ts publish": "Waits for the expiry of the live state.",
  "transportStore.ts checkEnd": "Waits for the end of the sign-in, which can be further away than one timer reaches.",
  "connectionGrace.ts finish": "Waits for the rest of a deadline that moved.",
  "startupReadiness.ts nameSteps": "Waits until the next line may be shown.",
  "saved-data-entry.js again": "Asks again after a failure, each time later.",
  "saved-data-entry.js check": "Asks again when no answer arrives.",
};

const noRepeatedTimer = {
  meta: { schema: false },
  create({ filename, options: [allowed], report, sourceCode }) {
    const named = new Map();
    const timers = [];
    const words = node => sourceCode.getTokens(node).map(({ value }) => value);
    return {
      "FunctionDeclaration, MethodDefinition, VariableDeclarator[init.type=/Function/]"(node) {
        named.set((node.id ?? node.key).name, words(node.body ?? node.value ?? node.init));
      },
      "CallExpression:matches([callee.name=/^set(Timeout|Interval)$/], [callee.property.name=/^set(Timeout|Interval)$/])"(node) { timers.push(node); },
      "Program:exit"() {
        for (const node of timers) {
          const around = sourceCode.getAncestors(node).slice(0, -1);
          const names = around.flatMap(({ id, key }) => (id ?? key)?.name ?? []);
          // Every name that the callback reaches through the functions of this file.
          const reached = new Set(words(node.arguments[0]));
          for (const name of reached) for (const word of named.get(name) ?? []) reached.add(word);
          const repeats = (node.callee.property ?? node.callee).name === "setInterval"
            || around.some(({ type }) => /^(?:For|While|DoWhile)/.test(type)) || names.some(name => reached.has(name));
          if (repeats && !(`${path.basename(filename)} ${names.at(-1)}` in allowed)) {
            report({ node, message: "This timer repeats. Read the state that the program pushes, or name the timer in repeatedTimers with a reason." });
          }
        }
      },
    };
  },
};

const baseRules = {
  // Base recommended rules
  ...js.configs.recommended.rules,
  ...tsPlugin.configs.recommended.rules,
  ...reactPlugin.configs.recommended.rules,
  ...jsxA11yPlugin.configs.recommended.rules,
  ...importPlugin.configs.recommended.rules,
  ...importPlugin.configs.typescript.rules,

  // Style consistency
  quotes: ["error", "single", { avoidEscape: true }],
  "jsx-quotes": ["error", "prefer-double"],

  // MUI v9 and design-system guardrails
  "no-restricted-imports": [
    "error",
    {
      paths: [
        {
          name: "@mui/icons-material",
          message:
            "Import icons by path (e.g. @mui/icons-material/Delete) for tree-shaking.",
        },
        {
          name: "@mui/styles",
          message:
            "The JSS styling engine is removed in MUI v9. Use the sx prop or styled().",
        },
        {
          name: "@mui/material/styles",
          importNames: ["makeStyles", "withStyles", "createMuiTheme"],
          message:
            "Legacy styling API. Use the sx prop, styled(), or createTheme.",
        },
      ],
      patterns: [
        {
          group: ["@material-ui", "@material-ui/*"],
          message: "Legacy MUI v4 packages. Use @mui/* v9.",
        },
      ],
    },
  ],
  "no-restricted-properties": "warn",
  "no-restricted-syntax": [
    "error",
    {
      selector:
        "MemberExpression[object.type='Identifier'][object.name='theme'][property.name='palette']",
      message:
        "Use theme.vars.palette.* so color-scheme switching works; theme.palette.* bypasses the CSS variables.",
    },
    {
      selector: ":matches(Literal[value=/(?<!-thumb):hover/], TemplateElement[value.raw=/:hover/])",
      message: "The theme has the look of controls that are pointed at. Use interaction() of createTheme.ts for another one, so that a tap doesn't leave it.",
    },
  ],
  "import/no-unresolved": "warn",
  "@typescript-eslint/no-explicit-any": "warn",
  "no-undef": "warn",

  // Ensure ESLint doesn't complain about missing extensions for TS/JS imports
  "import/extensions": [
    "warn",
    "ignorePackages",
    {
      ts: "never",
      tsx: "never",
      js: "never",
      jsx: "never",
    },
  ],

  // Accessibility
  "jsx-a11y/alt-text": "warn",
  "jsx-a11y/anchor-is-valid": "warn",
  "jsx-a11y/no-static-element-interactions": "warn",
  "jsx-a11y/no-noninteractive-element-interactions": "warn",
  "jsx-a11y/mouse-events-have-key-events": "warn",
  "jsx-a11y/aria-role": "warn",
  "jsx-a11y/aria-props": "warn",
  "jsx-a11y/no-redundant-roles": "warn",
  "jsx-a11y/role-has-required-aria-props": "warn",

  // React
  "react/prop-types": "off",
  "react/react-in-jsx-scope": "off",
  "react/jsx-uses-react": "off",
  "react/jsx-uses-vars": "warn",

  // Import order
  "import/order": [
    "warn",
    {
      groups: [
        "builtin",
        "external",
        "internal",
        ["parent", "sibling", "index"],
      ],
      alphabetize: { order: "asc", caseInsensitive: true },
    },
  ],
};

export default [
  {
    files: ['browser-tasks/**/*.js', 'setup-code/**/*.js', 'onboarding/**/*.js', 'shared-setup/**/*.js', 'tests/**/*.test.js'],
    languageOptions: { ecmaVersion: 'latest', sourceType: 'module', globals: { ...globals.browser } },
    rules: { ...js.configs.recommended.rules },
  },
  {
    // The pages of the app import these modules.
    files: ['shared-setup/**/*.js'],
    plugins: { timers: { rules: { "no-repeat": noRepeatedTimer } } },
    rules: { "timers/no-repeat": ["error", repeatedTimers] },
  },
  {
    // Ignore build artifacts, dependencies, and generated sources
    ignores: [
      "node_modules/",
      "dist/",
      "build/",
      "src/theme/generated/**",
      "onboarding/generated-contract.js",
      "shared-setup/generated-enrollment.js",
      "src/types/backend.ts",
      ".vite/",
      ".swc/",
      ".ds-sync/",
      "ds-bundle/",
      ".design-sync/.cache/",
      ".design-sync/learnings/",
      "test-fixtures/",
    ],
  },
  {
    files: ["src/**/*.{ts,tsx}"],
    languageOptions: {
      parser: tsParser,
      parserOptions: {
        tsconfigRootDir: import.meta.dirname,
        project: ["./tsconfig.json"],
        ecmaVersion: 2021,
        sourceType: "module",
      },
      globals: {
        ...globals.browser,
        NodeJS: "readonly",
        React: "readonly",
      },
    },
    plugins: {
      "@typescript-eslint": tsPlugin,
      react: reactPlugin,
      "jsx-a11y": jsxA11yPlugin,
      import: importPlugin,
      timers: { rules: { "no-repeat": noRepeatedTimer } },
    },
    settings: {
      react: { version: "detect" },
      "import/resolver": {
        typescript: {
          project: "./tsconfig.json",
          alwaysTryTypes: true,
        },
        node: {
          extensions: [".js", ".jsx", ".ts", ".tsx"],
        },
      },
    },
    rules: { ...baseRules, "timers/no-repeat": ["error", repeatedTimers] },
  },
  {
    files: [".design-sync/**/*.{ts,tsx}"],
    languageOptions: {
      parser: tsParser,
      parserOptions: {
        tsconfigRootDir: import.meta.dirname,
        project: ["./.design-sync/tsconfig.json"],
        ecmaVersion: 2021,
        sourceType: "module",
      },
      globals: {
        ...globals.browser,
        NodeJS: "readonly",
        React: "readonly",
      },
    },
    plugins: {
      "@typescript-eslint": tsPlugin,
      react: reactPlugin,
      "jsx-a11y": jsxA11yPlugin,
      import: importPlugin,
    },
    settings: {
      react: { version: "detect" },
      "import/resolver": {
        typescript: {
          project: "./.design-sync/tsconfig.json",
          alwaysTryTypes: true,
        },
        node: {
          extensions: [".js", ".jsx", ".ts", ".tsx"],
        },
      },
    },
    rules: baseRules,
  },
  {
    files: ["tests/**/*.{ts,tsx}"],
    languageOptions: {
      parser: tsParser,
      parserOptions: {
        tsconfigRootDir: import.meta.dirname,
        ecmaVersion: 2021,
        sourceType: "module",
      },
      globals: {
        ...globals.browser,
        ...globals.node,
        NodeJS: "readonly",
        React: "readonly",
      },
    },
    plugins: {
      "@typescript-eslint": tsPlugin,
      react: reactPlugin,
      "jsx-a11y": jsxA11yPlugin,
      import: importPlugin,
    },
    settings: {
      react: { version: "detect" },
      "import/resolver": {
        typescript: {
          project: "./tsconfig.json",
          alwaysTryTypes: true,
        },
        node: {
          extensions: [".js", ".jsx", ".ts", ".tsx"],
        },
      },
    },
    rules: {
      ...baseRules,
      "react/jsx-key": "off",
      "@typescript-eslint/no-explicit-any": "off",
      "@typescript-eslint/no-unused-vars": "off",
      "no-undef": "off",
      "import/order": "off",
    },
  },
  {
    // These files execute directly under Node ESM rather than through Vite.
    files: ["src/theme/{generate-theme,intent-contracts,color-validation,chart-qualification,token-consumers}.ts"],
    rules: {
      "import/extensions": ["error", "ignorePackages", { ts: "always" }],
    },
  },
  {
    files: ["scripts/**/*.{js,ts}", "*.{js,ts,cjs,mjs}"],
    languageOptions: {
      parser: tsParser,
      parserOptions: {
        tsconfigRootDir: import.meta.dirname,
        ecmaVersion: 2021,
        sourceType: "module",
      },
      globals: {
        ...globals.node,
        NodeJS: "readonly",
      },
    },
    plugins: {
      "@typescript-eslint": tsPlugin,
      import: importPlugin,
    },
    rules: {
      ...js.configs.recommended.rules,
      ...tsPlugin.configs.recommended.rules,
      "no-undef": "off",
      "import/no-unresolved": "off",
      "@typescript-eslint/no-require-imports": "off",
    },
  },
];
