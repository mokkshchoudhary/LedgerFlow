import { execFileSync } from "node:child_process";
import { resolve } from "node:path";
type CredentialUser = { password?: unknown };
type CredentialBundle = { merchant_id?: unknown; users?: Record<string, CredentialUser> };
export type LiveRole = "owner" | "operator" | "reviewer" | "viewer";
export type LiveCredentials = {
  merchantId: string;
  users: Record<LiveRole, { username: string; password: string }>;
};

export function readLiveCredentials(): LiveCredentials {
  let credentials: CredentialBundle;
  try {
    const output = execFileSync(
      "docker",
      ["compose", "exec", "-T", "api", "ledgerflow", "demo", "credentials"],
      {
        cwd: resolve(process.cwd(), "..", ".."),
        encoding: "utf8",
        windowsHide: true,
        stdio: ["ignore", "pipe", "ignore"],
      },
    );
    credentials = JSON.parse(output) as CredentialBundle;
  } catch {
    throw new Error("Live Playwright setup could not read the local demo credentials.");
  }

  const findUser = (role: LiveRole) =>
    Object.entries(credentials.users ?? {}).find(
      ([username, value]) => username.endsWith(`-${role}`) && typeof value.password === "string",
    );
  const owner = findUser("owner");
  const operator = findUser("operator");
  const reviewer = findUser("reviewer");
  const viewer = findUser("viewer");
  if (
    typeof credentials.merchant_id !== "string" ||
    !owner ||
    !operator ||
    !reviewer ||
    !viewer ||
    typeof owner[1].password !== "string" ||
    typeof operator[1].password !== "string" ||
    typeof reviewer[1].password !== "string" ||
    typeof viewer[1].password !== "string"
  ) {
    throw new Error("Live Playwright setup received an incomplete local demo credential bundle.");
  }

  return {
    merchantId: credentials.merchant_id,
    users: {
      owner: { username: owner[0], password: owner[1].password },
      operator: { username: operator[0], password: operator[1].password },
      reviewer: { username: reviewer[0], password: reviewer[1].password },
      viewer: { username: viewer[0], password: viewer[1].password },
    },
  };
}
