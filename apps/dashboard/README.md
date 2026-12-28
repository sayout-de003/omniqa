# OmniQA dashboard

React, TypeScript, Vite, Tailwind, TanStack Query, React Router. Talks to the API on its own origin (`/api/v1`); the dev server
proxies there (`OMNIQA_API`, default `http://127.0.0.1:8400`).

    npm install        # npm ci once package-lock.json is committed
    npm test           # component tests
    npm run build      # type check and build into dist/
    npm run e2e        # smoke and axe tests of the built app against canned answers

- `src/api/endpoints.ts` lists every path used. `tests/unit/test_dashboard_api_paths.py` checks them against the API.
- `src/components/ui.tsx` holds the shared controls. Status always has an icon and a word, never only a color.
- Captured evidence is hostile. Only raster images, WebM and plain text are shown; HTML and SVG can only be downloaded.
- Links and redirects to other sites go through `src/lib/leave.ts`: https only, or http on this machine.
- A secret the API shows once stays in its dialog: reset the mutation when the dialog closes.
- A 403 `step_up_required` is handled in `src/api/client.ts` for every call: it asks once and repeats the call.
