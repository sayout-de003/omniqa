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
