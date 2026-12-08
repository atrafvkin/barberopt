export const roles = ["owner", "admin", "master"] as const;
export type Role = (typeof roles)[number];

export interface AccountView {
  id: string;
  email: string;
  role: Role;
  employee_id: string | null;
  organization_id: string;
}

export class LoginError extends Error {}

function authRequest(path: "me" | "login" | "logout", init: RequestInit = {}) {
  const timeout = AbortSignal.timeout(10_000);
  const signal = init.signal ? AbortSignal.any([init.signal, timeout]) : timeout;

  return fetch(`/api/v1/auth/${path}`, {
    ...init,
    credentials: "same-origin",
    mode: "same-origin",
    redirect: "error",
    cache: "no-store",
    signal,
  });
}

async function parseAccount(response: Response): Promise<AccountView> {
  if (!response.ok) {
    throw new Error("account request failed");
  }

  const account: unknown = await response.json();
  if (!account || typeof account !== "object") {
    throw new Error("unexpected account response");
  }

  const { id, email, role, employee_id, organization_id } = account as Record<string, unknown>;
  if (
    typeof id !== "string" ||
    typeof email !== "string" ||
    !roles.some((knownRole) => knownRole === role) ||
    (employee_id !== null && typeof employee_id !== "string") ||
    typeof organization_id !== "string"
  ) {
    throw new Error("unexpected account response");
  }

  return { id, email, role: role as Role, employee_id, organization_id };
}

export async function getSession(signal: AbortSignal): Promise<AccountView | null> {
  const response = await authRequest("me", { signal });
  return response.status === 401 ? null : parseAccount(response);
}

export async function signIn(email: string, password: string): Promise<AccountView> {
  const response = await authRequest("login", {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      "X-Barberopt-Request": "1",
    },
    body: JSON.stringify({ email, password }),
  });

  if (response.status === 401) {
    throw new LoginError("проверьте электронную почту и пароль");
  }

  if (response.status === 429) {
    throw new LoginError("слишком много попыток. попробуйте позже");
  }

  return parseAccount(response);
}

export async function signOut(): Promise<void> {
  const response = await authRequest("logout", {
    method: "POST",
    headers: { "X-Barberopt-Request": "1" },
  });

  if (!response.ok && response.status !== 401) {
    throw new Error("logout request failed");
  }
}
