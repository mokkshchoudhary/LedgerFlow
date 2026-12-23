import { access } from "node:fs/promises";
import { spawn } from "node:child_process";
import { fileURLToPath } from "node:url";
import path from "node:path";

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "../../..");
const schema = path.join(root, "contracts/openapi.json");
const output = path.join(path.dirname(fileURLToPath(import.meta.url)), "../src/lib/openapi.d.ts");

try {
  await access(schema);
} catch {
  console.error(`Cannot generate API types: ${schema} does not exist yet.`);
  process.exit(1);
}

const executable = process.platform === "win32" ? "openapi-typescript.cmd" : "openapi-typescript";
const child = spawn(executable, [schema, "-o", output], {
  stdio: "inherit",
  shell: process.platform === "win32",
});
child.on("exit", (code) => process.exit(code ?? 1));
