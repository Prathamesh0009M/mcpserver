#!/usr/bin/env node
/**
 * MCP server (stdio) for Cursor / Claude.
 * Forwards tool calls to the Fusion add-in HTTP bridge (Python + Fusion API).
 *
 * Env:
 *   FUSION_BRIDGE_URL — default http://127.0.0.1:8767
 */
import { Server } from "@modelcontextprotocol/sdk/server/index.js";
import { StdioServerTransport } from "@modelcontextprotocol/sdk/server/stdio.js";
import {
  CallToolRequestSchema,
  ListToolsRequestSchema,
} from "@modelcontextprotocol/sdk/types.js";

const FUSION_BRIDGE_URL = (
  process.env.FUSION_BRIDGE_URL || "http://127.0.0.1:8767"
).replace(/\/$/, "");

async function bridgeCall(name, args) {
  const url = `${FUSION_BRIDGE_URL}/mcp-tool`;
  const controller = new AbortController();
  const t = setTimeout(() => controller.abort(), 120_000);
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ tool: name, arguments: args ?? {} }),
      signal: controller.signal,
    });
    const text = await res.text();
    if (!res.ok) {
      throw new Error(`Fusion bridge ${res.status}: ${text}`);
    }
    try {
      return JSON.parse(text);
    } catch {
      return { raw: text };
    }
  } finally {
    clearTimeout(t);
  }
}

const TOOL_NAMES = [
  "check_collisions",
  "find_interference",
  "validate_assembly",
  "detect_missing_constraints",
  "simulate_motion",
  "analyze_joint_limits",
  "repair_alignment",
  "check_manufacturing_risk",
];

function toolMeta(name) {
  const common = {
    type: "object",
    properties: {},
    additionalProperties: false,
  };
  const descriptions = {
    check_collisions:
      "Report solid body interferences (overlapping volume) in the active design assembly.",
    find_interference: "Alias-style interference pass across assembly bodies.",
    validate_assembly:
      "High-level checks: grounded root, joint graph connectivity, obvious issues.",
    detect_missing_constraints:
      "Heuristic: occurrences without assembly joints / rigid groups (may still be valid if grounded).",
    simulate_motion:
      "Placeholder motion summary from joint types (full kinematics not simulated here).",
    analyze_joint_limits:
      "List joints and motion types; revolute limits where exposed by API.",
    repair_alignment:
      "Returns text suggestions only; does not modify the model.",
    check_manufacturing_risk:
      "Heuristic flags (thin features / scale) — not a full CAM validation.",
  };
  return {
    name,
    description: descriptions[name] || name,
    inputSchema: common,
  };
}

const server = new Server(
  { name: "fusion-ai-assembly-mcp", version: "0.1.0" },
  { capabilities: { tools: {} } }
);

server.setRequestHandler(ListToolsRequestSchema, async () => ({
  tools: TOOL_NAMES.map(toolMeta),
}));

server.setRequestHandler(CallToolRequestSchema, async (request) => {
  const name = request.params.name;
  const args = request.params.arguments ?? {};
  if (!TOOL_NAMES.includes(name)) {
    return {
      content: [{ type: "text", text: `Unknown tool: ${name}` }],
      isError: true,
    };
  }
  try {
    const data = await bridgeCall(name, args);
    return {
      content: [
        {
          type: "text",
          text: typeof data === "string" ? data : JSON.stringify(data, null, 2),
        },
      ],
    };
  } catch (e) {
    const msg =
      e instanceof Error ? e.message : String(e);
    const hint =
      "\n\nEnsure Fusion 360 is running, the AssemblyErrorBridge add-in is started, and FUSION_BRIDGE_URL matches the add-in port (default 8767).";
    return {
      content: [{ type: "text", text: msg + hint }],
      isError: true,
    };
  }
});

async function main() {
  const transport = new StdioServerTransport();
  await server.connect(transport);
}

main().catch((err) => {
  console.error(err);
  process.exit(1);
});
