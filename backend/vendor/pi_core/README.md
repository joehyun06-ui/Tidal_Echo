# Pi agent core

MIT-licensed browser bundle of runAgentLoop from earendil-works/pi, pinned to v1.12.0.
Includes code from pi-agent-core, pi-ai and pi-schema only. No default provider, shell or host bridge.
Recreate in a clean temporary directory with Node 24 and copy agent.js here.

```sh
npm install --ignore-scripts --no-audit --no-fund @earendil-works/pi-agent-core@1.12.0 esbuild@0.28.2
echo 'export {runAgentLoop} from "@earendil-works/pi-agent-core";' > task.mjs
node_modules/.bin/esbuild task.mjs --bundle --minify --format=iife --global-name=Pi --platform=browser --outfile=agent.js
```
