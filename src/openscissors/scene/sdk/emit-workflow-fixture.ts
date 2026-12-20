/** Print canonical workflow fixture scenes to stdout as one JSON object. */
import { canonicalJson } from "./scene.ts";
import { workflowFixtures } from "./workflow-fixture.ts";

const fixtures = workflowFixtures();
const payload: Record<string, unknown> = {};
for (const key of Object.keys(fixtures).sort()) {
  payload[key] = fixtures[key];
}
process.stdout.write(canonicalJson(payload) + "\n");
