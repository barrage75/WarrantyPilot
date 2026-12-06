import type { ReactNode } from "react";
import { OperatorContext, type SessionUser } from "@/operator-state";
import { sessionUser } from "./session-fixture";

export function TestSession({ children, user = sessionUser }: { children: ReactNode; user?: SessionUser | null }) {
 return <OperatorContext.Provider value={{ user, personId: user?.person_id ?? "", isAdmin: user?.role === "admin", logout: () => undefined }}>{children}</OperatorContext.Provider>;
}
