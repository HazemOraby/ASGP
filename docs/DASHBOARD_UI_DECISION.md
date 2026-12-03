# Dashboard UI choice (ASGP-37)

Status: implementation choice for ASGP-37. Continue with plain React + CSS for this iteration. The assigned project member accepted this choice and asked us to proceed without recording a separate agreement in Linear.

## Criteria

The dashboard needs audit tables, approval cards, policy forms and charts. It must run locally with no external AI API. We also care about migration effort, bundle size, accessibility, licence, maintenance and team familiarity.

| Option | Fit | Migration and bundle | Local operation | Decision |
| --- | --- | --- | --- | --- |
| Plain React + CSS | Fits the current screens; we own the UI and accessibility work | Lowest immediate migration and no new runtime dependency | Yes | **Chosen for this iteration** |
| Component library (Mantine, MUI, or shadcn/ui) | Stronger ready-made tables, dialogs and forms | New dependencies and visual migration; measure bundle before adopting | Can run locally | Revisit with the policy forms in ASGP-9 |
| Agent UI SDK (CopilotKit, assistant-ui, AG-UI) | Geared toward chat or agent streams rather than this dashboard's audit and approval workflow | More integration work and protocol assumptions | Needs explicit review of all outbound requests | No current need |

The current implementation has a small number of bespoke views and no chat surface. Keep React + CSS while splitting pages and fixing the approval review flow. If ASGP-9 requires many complex forms, prototype a component library against one policy form and compare keyboard use, styles and production bundle size before changing direction. No new tool may send data to an external AI API.

The current production build is about 221 kB JavaScript (69 kB gzip) and 18 kB CSS (4.6 kB gzip). This is a baseline, not an estimated size for another library. The current dashboard uses system fonts and does not need a remote font service. We do not know the team's familiarity with the candidate libraries; ask the team before adopting one.

The official repositories list MIT licences for [Mantine](https://github.com/mantinedev/mantine/blob/master/LICENSE), [MUI](https://github.com/mui/material-ui/blob/master/LICENSE), [CopilotKit](https://github.com/CopilotKit/CopilotKit/blob/main/LICENSE), and [assistant-ui](https://github.com/assistant-ui/assistant-ui/blob/main/LICENSE). Their repository activity and dependency trees should be reviewed at adoption time. AG-UI is a protocol rather than a direct replacement for tables and forms.

## Open review

- Verify maintenance, exact dependency licences, and measured bundle impact before adding a third-party UI library. None is introduced in this change.
