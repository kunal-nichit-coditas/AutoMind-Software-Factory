---
id: sunset-ui
title: Sunset UI components
applies_when_files: ["package.json"]
applies_when_text: ["react", "vue", "svelte", "angular"]
violation_deps: ["@mui/material", "antd", "@chakra-ui/react", "@mantine/core", "react-bootstrap", "semantic-ui-react"]
violation_text: []
required_text: []
min_text_markers: 1
---
# Sunset UI (Coditas UI component library)

Coditas web apps build their UI from **Sunset UI**, the Coditas component library. Prefer its components over
hand-rolled ones, and do not add a competing UI library.

Known: the docs are at https://sunset-ui.therixai.com/docs/getting-started and sit behind Potato login, so they could
not be read when this file was written.

## TODO: fill in from the Sunset UI docs (until then do not invent package names or APIs)
- [ ] npm package name and the install command
- [ ] provider / theme setup (where to wrap the app)
- [ ] CSS or style import line
- [ ] component list and import style
- [ ] then set `required_text` in the front-matter to the package name, so REPORT.md can show whether it is used

## Violation signals
General reasoning (not from the docs): adding another UI kit such as `@mui/material`, `antd`, `@chakra-ui/react`,
`@mantine/core`, `react-bootstrap` or `semantic-ui-react` to the dependency manifest. If the existing app already
uses one, leave it alone and say so; only new additions are blocked.
