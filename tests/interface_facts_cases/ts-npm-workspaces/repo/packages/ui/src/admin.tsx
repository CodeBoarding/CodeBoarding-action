import React, { useState } from "react";
import type { ReactNode } from "react";

export function Admin(props: { children: ReactNode }) {
  const [open] = useState(false);
  return open ? <div>{props.children}</div> : null;
}
