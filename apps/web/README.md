# LedgerFlow dashboard

The operator dashboard of [LedgerFlow](../../README.md), built with Next.js, TypeScript and Tailwind CSS. It reads live
data from the LedgerFlow API through a proxy on its own address.

The main README explains how to start the whole application with Docker Compose. The dashboard then runs at
<http://127.0.0.1:3100>.

Run these commands in this folder:

| Command                                 | What it does                                                  |
| --------------------------------------- | ------------------------------------------------------------- |
| `npm ci`                                | Install the locked dependencies                               |
| `npm run lint` and `npm run typecheck`  | Check the code                                                |
| `npm run test`                          | Run the unit tests                                            |
| `npm run build`                         | Build for production                                          |
| `npx playwright test --project=screens` | Run the browser tests with prepared API replies (build first) |
| `npm run e2e:live`                      | Run the browser tests against the running application         |
| `npm run api:types`                     | Generate the API types from the OpenAPI contract              |
