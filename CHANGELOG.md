# Changelog (app)

Every version bump gets a line here with the reason. `requires_infra` is the lowest infra version the app works with.

| Version | requires_infra | Why |
|---|---|---|
| 1.0.0 | 1.0.0 | First complete version: file list with download links. |
| 1.0.1 | 1.0.0 | Test release to try the tag flow of Pipeline 2 for the first time. |
| 1.0.2 | 1.0.0 | Second test release, to check that the footer shows the new version after a deploy. |
| 1.1.0 | 1.1.0 | Upload button and a file-manager look. Needs infra 1.1.0 because the API must allow calls from the browser (CORS). |
| 1.1.1 | 1.1.1 | Upload button did not work: the web server forbids inline scripts, so the script moved to its own file (`/app.js`). Needs infra 1.1.1, which lets the browser connect to the upload API. Also the Windows 95 look. |
