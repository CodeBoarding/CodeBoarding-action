import React from "react";
import { debounce, throttle as th } from "lodash";
import * as path from "node:path";
import fs from "fs";
import type { Props } from "@acme/ui";
import { Admin } from "@acme/ui/admin";
import "./styles.css";
import "zone.js";
import type { Config } from "acme-config";
import {
  first,
  second as two,
} from "acme-multi";
import fp from "lodash/fp";
export { helper } from "acme-helpers";
export * from "acme-all";
export * as ns from "acme-ns";
export type { Shape } from "acme-shapes";
import legacy = require("acme-legacy");
const leftPad = require("left-pad")
const modName = "acme-dynamic-name";
const dyn = require(modName)
// import fake from "comment-fake";
/* const x = require("block-comment-fake") */
const s = "import y from 'string-fake'";
const t = `require("template-fake")`;
export const local = 1;
export { local as alias };

export async function load() {
  const lazy = await import("acme-lazy")
  return lazy;
}
