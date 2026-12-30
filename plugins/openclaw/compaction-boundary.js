/*
 * Copyright (c) 2026 Huawei Technologies Co., Ltd.
 * oGMemory is licensed under Mulan PSL v2.
 * You can use this software according to the terms and conditions of the Mulan PSL v2.
 * You may obtain a copy of Mulan PSL v2 at:
 *          http://license.coscl.org.cn/MulanPSL2
 * THIS SOFTWARE IS PROVIDED ON AN "AS IS" BASIS, WITHOUT WARRANTIES OF ANY KIND,
 * EITHER EXPRESS OR IMPLIED, INCLUDING BUT NOT LIMITED TO NON-INFRINGEMENT,
 * MERCHANTABILITY OR FIT FOR A PARTICULAR PURPOSE.
 * See the Mulan PSL v2 for more details.
 */

import { realpathSync } from "node:fs";
import { createRequire } from "node:module";
import { pathToFileURL } from "node:url";

async function loadHostSessionManager() {
  const resolvers = [createRequire(import.meta.url)];
  if (process.argv[1]) {
    resolvers.push(createRequire(realpathSync(process.argv[1])));
  }
  for (const specifier of ["openclaw/plugin-sdk/agent-sessions", "@mariozechner/pi-coding-agent"]) {
    for (const resolver of resolvers) {
      let filename;
      try {
        filename = resolver.resolve(specifier);
      } catch (error) {
        if (["MODULE_NOT_FOUND", "ERR_PACKAGE_PATH_NOT_EXPORTED"].includes(error.code)) continue;
        throw error;
      }
      return import(pathToFileURL(filename).href);
    }
  }
  throw new Error("OpenClaw SessionManager unavailable: host SDK and legacy session package could not be resolved");
}

const TAKEOVER_COMPACTION_BOUNDARY_CUSTOM_TYPE =
  "og-memory:takeover-compaction-boundary";

function normalizeString(value) {
  return typeof value === "string" ? value.trim() : "";
}

function getBranch(sessionManager) {
  if (typeof sessionManager?.getBranch !== "function") {
    return [];
  }
  const branch = sessionManager.getBranch();
  return Array.isArray(branch) ? branch : [];
}

function getEntryId(entry) {
  return normalizeString(entry?.id);
}

function getMessageRole(entry) {
  return entry?.type === "message" ? normalizeString(entry.message?.role) : "";
}

function isToolResultMessage(message) {
  const role = normalizeString(message?.role);
  const type = normalizeString(message?.type);
  return role === "toolResult" || role === "tool" || type === "toolResult";
}

function blockType(block) {
  return normalizeString(block?.type).toLowerCase();
}

function messageHasToolCall(message) {
  const role = normalizeString(message?.role);
  if (role !== "assistant") {
    return false;
  }
  if (
    (Array.isArray(message?.toolCalls) && message.toolCalls.length > 0) ||
    (Array.isArray(message?.tool_calls) && message.tool_calls.length > 0) ||
    (Array.isArray(message?.functionCall) && message.functionCall.length > 0) ||
    (Array.isArray(message?.function_call) && message.function_call.length > 0)
  ) {
    return true;
  }
  const objectToolCall =
    (message?.functionCall &&
      typeof message.functionCall === "object" &&
      !Array.isArray(message.functionCall)) ||
    (message?.function_call &&
      typeof message.function_call === "object" &&
      !Array.isArray(message.function_call));
  if (objectToolCall) {
    return true;
  }
  const stopReason = normalizeString(message?.stopReason).toLowerCase();
  if (["tool_calls", "tooluse", "tool_use", "function_call"].includes(stopReason)) {
    return true;
  }
  const content = message?.content;
  const blocks = Array.isArray(content)
    ? content
    : content && typeof content === "object"
      ? [content]
      : [];
  return blocks.some((block) =>
    [
      "function_call",
      "function_calls",
      "functioncall",
      "functioncalls",
      "tool_use",
      "toolcall",
      "tool_call",
      "tooluse",
    ].includes(blockType(block)),
  );
}

function tailContainsUnsafeToolBlock(branch, startIndex) {
  for (let i = Math.max(0, startIndex); i < branch.length; i += 1) {
    const entry = branch[i];
    if (entry?.type !== "message") {
      continue;
    }
    const message = entry.message;
    if (isToolResultMessage(message) || messageHasToolCall(message)) {
      return true;
    }
  }
  return false;
}

function findBranchIndexById(branch, id) {
  const normalizedId = normalizeString(id);
  if (!normalizedId) {
    return -1;
  }
  return branch.findIndex((entry) => getEntryId(entry) === normalizedId);
}

function isSafeBoundaryId(branch, id) {
  const index = findBranchIndexById(branch, id);
  return index >= 0 && !tailContainsUnsafeToolBlock(branch, index);
}

function findLatestSafeTailBoundary(branch) {
  for (const preferredRole of ["user", "assistant"]) {
    for (let i = branch.length - 1; i >= 0; i -= 1) {
      const entry = branch[i];
      if (entry?.type !== "message" || getMessageRole(entry) !== preferredRole) {
        continue;
      }
      if (!tailContainsUnsafeToolBlock(branch, i)) {
        return getEntryId(entry);
      }
    }
  }

  for (let i = branch.length - 1; i >= 0; i -= 1) {
    const entry = branch[i];
    if (entry?.type === "message" && !tailContainsUnsafeToolBlock(branch, i)) {
      return getEntryId(entry);
    }
  }
  return "";
}

function isManualCompaction(params) {
  const trigger = normalizeString(params?.runtimeContext?.trigger);
  return (
    trigger === "manual" ||
    (params?.force === true && params?.compactionTarget === "threshold")
  );
}

function chooseTakeoverCompactionBoundary({
  branch,
  currentLeafId,
  upstreamFirstKeptEntryId,
  params,
}) {
  const upstream = normalizeString(upstreamFirstKeptEntryId);
  const safeTail = findLatestSafeTailBoundary(branch);
  const firstBranchId = getEntryId(branch[0]);

  if (branch.length === 0) {
    return {
      firstKeptEntryId: normalizeString(currentLeafId),
      hardCheckpoint: false,
      reason: "leaf_fallback",
    };
  }

  if (isManualCompaction(params)) {
    return {
      firstKeptEntryId: safeTail || normalizeString(currentLeafId),
      hardCheckpoint: true,
      reason: "manual",
    };
  }

  if (upstream && findBranchIndexById(branch, upstream) >= 0) {
    return {
      firstKeptEntryId: upstream,
      hardCheckpoint: false,
      reason: "upstream",
    };
  }

  if (safeTail) {
    return {
      firstKeptEntryId: safeTail,
      hardCheckpoint: false,
      reason: "safe_tail",
    };
  }

  return {
    firstKeptEntryId: firstBranchId || normalizeString(currentLeafId),
    hardCheckpoint: true,
    reason: "no_safe_tail",
  };
}

// Select once by capability. A failed async write may already have persisted.
function sdkMethod(owner, name) {
  const asyncMethod = owner?.[`${name}Async`];
  const method = typeof asyncMethod === "function" ? asyncMethod : owner?.[name];
  return typeof method === "function" ? method.bind(owner) : undefined;
}

function openHostSession(manager, target, file) {
  if (typeof manager?.openAsync === "function") return manager.openAsync(target ?? file);
  if (typeof manager?.open === "function") return manager.open(file || target);
  throw new Error("Host SessionManager.open unavailable");
}

async function appendTakeoverBoundaryMarker(sessionManager, data) {
  const append = sdkMethod(sessionManager, "appendCustomEntry");
  if (!append) {
    return "";
  }
  const returnedId = normalizeString(
    await append(TAKEOVER_COMPACTION_BOUNDARY_CUSTOM_TYPE, data),
  );
  if (returnedId) {
    return returnedId;
  }
  const leafEntry =
    typeof sessionManager.getLeafEntry === "function" ? sessionManager.getLeafEntry() : null;
  if (
    leafEntry?.type === "custom" &&
    leafEntry.customType === TAKEOVER_COMPACTION_BOUNDARY_CUSTOM_TYPE
  ) {
    return getEntryId(leafEntry);
  }
  return "";
}

function buildTakeoverBoundaryMarkerData({
  reason,
  currentLeafId,
  selectedFirstKeptEntryId,
  upstreamFirstKeptEntryId,
}) {
  return {
    kind: "takeover-compaction-boundary",
    reason: normalizeString(reason),
    previousLeafId: normalizeString(currentLeafId),
    selectedFirstKeptEntryId: normalizeString(selectedFirstKeptEntryId),
    upstreamFirstKeptEntryId: normalizeString(upstreamFirstKeptEntryId),
    createdAt: new Date().toISOString(),
  };
}

async function appendHardCheckpoint({
  sessionManager,
  appendCompaction,
  summary,
  tokensBefore,
  details,
  boundary,
  currentLeafId,
  upstreamFirstKeptEntryId,
}) {
  const markerEntryId = await appendTakeoverBoundaryMarker(
    sessionManager,
    buildTakeoverBoundaryMarkerData({
      reason: boundary.reason,
      currentLeafId,
      selectedFirstKeptEntryId: boundary.firstKeptEntryId,
      upstreamFirstKeptEntryId,
    }),
  );
  if (markerEntryId) {
    const compactionEntryId = await appendCompaction(
      summary,
      markerEntryId,
      tokensBefore,
      details,
    );
    return {
      firstKeptEntryId: markerEntryId,
      compactionEntryId,
      reused: false,
    };
  }

  const anchorCompactionEntryId = await appendCompaction(
    summary,
    boundary.firstKeptEntryId,
    tokensBefore,
    details,
  );
  const finalCompactionEntryId = await appendCompaction(
    summary,
    anchorCompactionEntryId,
    tokensBefore,
    details,
  );
  return {
    firstKeptEntryId: anchorCompactionEntryId,
    compactionEntryId: finalCompactionEntryId,
    reused: false,
  };
}

export async function appendTakeoverCompactionBoundary({
  sessionFile,
  summary,
  tokensBefore,
  details,
  params,
  upstreamFirstKeptEntryId,
  loadSessionManagerModule = loadHostSessionManager,
} = {}) {
  const target = params?.sessionTarget ?? params?.runtimeContext?.sessionTarget;
  const file = normalizeString(sessionFile);
  const normalizedSummary = typeof summary === "string" ? summary.trim() : "";
  const normalizedTokensBefore =
    Number.isFinite(tokensBefore) && tokensBefore >= 0 ? Math.floor(tokensBefore) : null;

  if ((!target && !file) || normalizedTokensBefore === null) {
    throw new Error("Compaction boundary requires sessionTarget or sessionFile and tokensBefore");
  }

  try {
    const mod = await loadSessionManagerModule();
    const sessionManager = await openHostSession(mod?.SessionManager, target, file);
    const appendCompaction = sdkMethod(sessionManager, "appendCompaction");
    if (!appendCompaction) {
      throw new Error("Host SessionManager.appendCompaction unavailable");
    }

    const leafEntry =
      typeof sessionManager.getLeafEntry === "function" ? sessionManager.getLeafEntry() : null;
    const leafId =
      typeof sessionManager.getLeafId === "function"
        ? String(sessionManager.getLeafId() ?? "").trim()
        : "";
    const currentLeafId =
      leafId || (leafEntry && typeof leafEntry.id === "string" ? leafEntry.id.trim() : "");
    const branch = getBranch(sessionManager);

    if (!currentLeafId) {
      throw new Error("Compaction session has no active leaf");
    }

    if (leafEntry?.type === "compaction") {
      const existingFirstKeptEntryId =
        typeof leafEntry.firstKeptEntryId === "string" && leafEntry.firstKeptEntryId.trim()
          ? leafEntry.firstKeptEntryId.trim()
          : currentLeafId;
      if (isManualCompaction(params) || !isSafeBoundaryId(branch, existingFirstKeptEntryId)) {
        return await appendHardCheckpoint({
          sessionManager,
          appendCompaction,
          summary: normalizedSummary,
          tokensBefore: normalizedTokensBefore,
          details,
          boundary: {
            firstKeptEntryId: existingFirstKeptEntryId,
            reason: isManualCompaction(params)
              ? "manual_existing_compaction"
              : "unsafe_existing_compaction",
          },
          currentLeafId,
          upstreamFirstKeptEntryId,
        });
      }
      return {
        firstKeptEntryId: existingFirstKeptEntryId,
        compactionEntryId: leafEntry.id,
        reused: true,
      };
    }

    const boundary = chooseTakeoverCompactionBoundary({
      branch,
      currentLeafId,
      upstreamFirstKeptEntryId,
      params,
    });

    if (boundary.hardCheckpoint) {
      return await appendHardCheckpoint({
        sessionManager,
        appendCompaction,
        summary: normalizedSummary,
        tokensBefore: normalizedTokensBefore,
        details,
        boundary,
        currentLeafId,
        upstreamFirstKeptEntryId,
      });
    }

    const compactionEntryId = await appendCompaction(
      normalizedSummary,
      boundary.firstKeptEntryId,
      normalizedTokensBefore,
      details,
    );
    return {
      firstKeptEntryId: boundary.firstKeptEntryId,
      compactionEntryId,
      reused: false,
    };
  } catch (err) {
    throw new Error(`Failed to persist takeover compaction boundary: ${err.message}`, { cause: err });
  }
}
