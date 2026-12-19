/** Print the canonical parity fixture document to stdout. */
import { parityFixtureScene } from "./fixture.ts";
import { canonicalJson } from "./scene.ts";

process.stdout.write(canonicalJson(parityFixtureScene()) + "\n");
