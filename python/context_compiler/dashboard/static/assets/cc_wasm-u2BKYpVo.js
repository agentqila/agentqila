/* @ts-self-types="./cc_wasm.d.ts" */

/**
 * The rule engine for edge workers, Deno and the browser: JSON text in and out, all behaviour in
 * `cc_rules::host::JsonEngine` (this class only marshals). The host passes the time (`now`, epoch seconds).
 *
 * Host loop for one request:
 * 1. `beforeRequest(ctx, body)`. If `block` is set, the request is refused (record the outcome, call `requestDone`).
 * 2. Unless `ctx.advisory` is true, sleep `throttle.wait_ms` (already capped at 60 s).
 * 3. If `throttle.slot_wait` is set the request is queued for a subagent slot: `request` is `null` and its edits are
 *    still `done` (planned, not applied). Keep calling `slotWait` (sleeping `wait_ms` between calls while `state` is
 *    `"wait"`); the final answer carries `outcome` (the finalised `beforeRequest` output, with the edits applied) and
 *    `block` / `over` / `events`. Record that `outcome` instead of the first one, and send its `request`, or the
 *    original body when that is `null`.
 * 4. Otherwise send `request`, or the original body when it is `null`.
 * 5. On every completion path call `requestDone`; on a response call `afterResponse` with the usage.
 *
 * Errors are thrown `Error`s whose message is the error text (for `loadRules`, the JSON array of rule errors).
 * A WebAssembly trap (`WebAssembly.RuntimeError`, e.g. an engine bug or out-of-memory) poisons the instance:
 * callers must discard the engine and create a new one (its counters start from zero; replay `setPrices`,
 * `setDayOffset`, `setStops`, `setBase`, `setDayBase` and `loadRules`).
 */
export class RuleEngine {
    __destroy_into_raw() {
        const ptr = this.__wbg_ptr;
        this.__wbg_ptr = 0;
        RuleEngineFinalization.unregister(this);
        return ptr;
    }
    free() {
        const ptr = this.__destroy_into_raw();
        wasm.__wbg_ruleengine_free(ptr, 0);
    }
    /**
     * Warm main conversations (JSON).
     * @param {number} now
     * @returns {string}
     */
    activeConversations(now) {
        let deferred1_0;
        let deferred1_1;
        try {
            const ret = wasm.ruleengine_activeConversations(this.__wbg_ptr, now);
            deferred1_0 = ret[0];
            deferred1_1 = ret[1];
            return getStringFromWasm0(ret[0], ret[1]);
        } finally {
            wasm.__wbindgen_free(deferred1_0, deferred1_1, 1);
        }
    }
    /**
     * One response's usage. `ctxJson`: `{run_id, root_run_id?, request_id, model?, client?, usage, content?, now}`.
     * Returns the outcome JSON plus `tool_calls` (one outcome per `tool_use` block of `content`).
     * @param {string} ctx_json
     * @returns {string}
     */
    afterResponse(ctx_json) {
        let deferred3_0;
        let deferred3_1;
        try {
            const ptr0 = passStringToWasm0(ctx_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_afterResponse(this.__wbg_ptr, ptr0, len0);
            var ptr2 = ret[0];
            var len2 = ret[1];
            if (ret[3]) {
                ptr2 = 0; len2 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred3_0 = ptr2;
            deferred3_1 = len2;
            return getStringFromWasm0(ptr2, len2);
        } finally {
            wasm.__wbindgen_free(deferred3_0, deferred3_1, 1);
        }
    }
    /**
     * The check before a request. `ctxJson`: `{run_id, root_run_id?, turn_seq?, starts_turn?, conv?, model?,
     * client?, subagent_type?, request_id?, tool_use_id?, now, note_tool_results?, advisory?}`; `bodyJson`: the raw
     * request. Returns the outcome JSON plus `request` (edited body or `null` when unchanged, always `null` while
     * queued for a slot), `request_id`, `turn_seq`, `starts_turn` and `tool_results` (one outcome per tool_result
     * block of the body).
     * @param {string} ctx_json
     * @param {string} body_json
     * @returns {string}
     */
    beforeRequest(ctx_json, body_json) {
        let deferred4_0;
        let deferred4_1;
        try {
            const ptr0 = passStringToWasm0(ctx_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ptr1 = passStringToWasm0(body_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len1 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_beforeRequest(this.__wbg_ptr, ptr0, len0, ptr1, len1);
            var ptr3 = ret[0];
            var len3 = ret[1];
            if (ret[3]) {
                ptr3 = 0; len3 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred4_0 = ptr3;
            deferred4_1 = len3;
            return getStringFromWasm0(ptr3, len3);
        } finally {
            wasm.__wbindgen_free(deferred4_0, deferred4_1, 1);
        }
    }
    /**
     * Validates and installs a rule set; returns the summary JSON. Throws the errors JSON array and keeps the
     * previous set on any error.
     * @param {string} json
     * @returns {string}
     */
    loadRules(json) {
        let deferred3_0;
        let deferred3_1;
        try {
            const ptr0 = passStringToWasm0(json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_loadRules(this.__wbg_ptr, ptr0, len0);
            var ptr2 = ret[0];
            var len2 = ret[1];
            if (ret[3]) {
                ptr2 = 0; len2 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred3_0 = ptr2;
            deferred3_1 = len2;
            return getStringFromWasm0(ptr2, len2);
        } finally {
            wasm.__wbindgen_free(deferred3_0, deferred3_1, 1);
        }
    }
    /**
     * A new engine with the default built-in rules and the bundled price table. `maxTracked` bounds the tracked
     * runs, requests and tool calls (default 10000).
     * @param {number | null} [max_tracked]
     */
    constructor(max_tracked) {
        const ret = wasm.ruleengine_new(isLikeNone(max_tracked) ? Number.MAX_SAFE_INTEGER : (max_tracked) >>> 0);
        this.__wbg_ptr = ret;
        RuleEngineFinalization.register(this, this.__wbg_ptr, this);
        return this;
    }
    /**
     * Indirect-injection hits withheld from a reply of the run (a count): the run's fact `request.indirect_injection`.
     * @param {string} run_id
     * @param {number} count
     */
    noteIndirectInjection(run_id, count) {
        const ptr0 = passStringToWasm0(run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        wasm.ruleengine_noteIndirectInjection(this.__wbg_ptr, ptr0, len0, count);
    }
    /**
     * The send `notifyTake` allowed at `at` failed: its slot re-opens after the failure cooldown (10 s).
     * @param {string} rule_id
     * @param {string} channel
     * @param {string} scope_key
     * @param {number} at
     */
    notifyFailed(rule_id, channel, scope_key, at) {
        const ptr0 = passStringToWasm0(rule_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ptr1 = passStringToWasm0(channel, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len1 = WASM_VECTOR_LEN;
        const ptr2 = passStringToWasm0(scope_key, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len2 = WASM_VECTOR_LEN;
        wasm.ruleengine_notifyFailed(this.__wbg_ptr, ptr0, len0, ptr1, len1, ptr2, len2, at);
    }
    /**
     * The notification rate gate: `false` means record the outcome "skipped: rate" and send nothing.
     * @param {string} rule_id
     * @param {string} channel
     * @param {string} scope_key
     * @param {number} now
     * @returns {boolean}
     */
    notifyTake(rule_id, channel, scope_key, now) {
        const ptr0 = passStringToWasm0(rule_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ptr1 = passStringToWasm0(channel, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len1 = WASM_VECTOR_LEN;
        const ptr2 = passStringToWasm0(scope_key, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len2 = WASM_VECTOR_LEN;
        const ret = wasm.ruleengine_notifyTake(this.__wbg_ptr, ptr0, len0, ptr1, len1, ptr2, len2, now);
        return ret !== 0;
    }
    /**
     * A request ended (call on every completion path, including blocked ones).
     * @param {string} run_id
     * @param {string} root_run_id
     * @param {string} request_id
     */
    requestDone(run_id, root_run_id, request_id) {
        const ptr0 = passStringToWasm0(run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ptr1 = passStringToWasm0(root_run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len1 = WASM_VECTOR_LEN;
        const ptr2 = passStringToWasm0(request_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len2 = WASM_VECTOR_LEN;
        wasm.ruleengine_requestDone(this.__wbg_ptr, ptr0, len0, ptr1, len1, ptr2, len2);
    }
    /**
     * The active rule set as JSON.
     * @returns {string}
     */
    rules() {
        let deferred1_0;
        let deferred1_1;
        try {
            const ret = wasm.ruleengine_rules(this.__wbg_ptr);
            deferred1_0 = ret[0];
            deferred1_1 = ret[1];
            return getStringFromWasm0(ret[0], ret[1]);
        } finally {
            wasm.__wbindgen_free(deferred1_0, deferred1_1, 1);
        }
    }
    /**
     * Pre-boot base of a root run (JSON `{root_run_id, family_cost?, turns?, runs?}`).
     * @param {string} base_json
     */
    setBase(base_json) {
        const ptr0 = passStringToWasm0(base_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.ruleengine_setBase(this.__wbg_ptr, ptr0, len0);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * Spend of the current day before this process started.
     * @param {string} day_key
     * @param {number} cost
     */
    setDayBase(day_key, cost) {
        const ptr0 = passStringToWasm0(day_key, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        wasm.ruleengine_setDayBase(this.__wbg_ptr, ptr0, len0, cost);
    }
    /**
     * The local UTC offset in seconds east.
     * @param {number} seconds
     */
    setDayOffset(seconds) {
        wasm.ruleengine_setDayOffset(this.__wbg_ptr, seconds);
    }
    /**
     * Replaces the price table (JSON).
     * @param {string} json
     */
    setPrices(json) {
        const ptr0 = passStringToWasm0(json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.ruleengine_setPrices(this.__wbg_ptr, ptr0, len0);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * Replaces the stopped run ids (JSON array of strings).
     * @param {string} ids_json
     */
    setStops(ids_json) {
        const ptr0 = passStringToWasm0(ids_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.ruleengine_setStops(this.__wbg_ptr, ptr0, len0);
        if (ret[1]) {
            throw takeFromExternrefTable0(ret[0]);
        }
    }
    /**
     * A request queued for a subagent slot asks whether it may go: `{state: "wait"|"go"|"over", wait_ms, over?,
     * message?, timed_out, block, events, outcome}`. Sleep `wait_ms` while `state` is `"wait"`; the final answer's
     * `outcome` (when not `null`) replaces the `beforeRequest` output and its `request` (or the original body when
     * `null`) is what to send.
     * @param {string} run_id
     * @param {string} root_run_id
     * @param {string} request_id
     * @param {number} now
     * @returns {string}
     */
    slotWait(run_id, root_run_id, request_id, now) {
        let deferred5_0;
        let deferred5_1;
        try {
            const ptr0 = passStringToWasm0(run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ptr1 = passStringToWasm0(root_run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len1 = WASM_VECTOR_LEN;
            const ptr2 = passStringToWasm0(request_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len2 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_slotWait(this.__wbg_ptr, ptr0, len0, ptr1, len1, ptr2, len2, now);
            var ptr4 = ret[0];
            var len4 = ret[1];
            if (ret[3]) {
                ptr4 = 0; len4 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred5_0 = ptr4;
            deferred5_1 = len4;
            return getStringFromWasm0(ptr4, len4);
        } finally {
            wasm.__wbindgen_free(deferred5_0, deferred5_1, 1);
        }
    }
    /**
     * Restart-guard status (JSON) for a session, or for all when `session` is undefined.
     * @param {string | null | undefined} session
     * @param {number} now
     * @returns {string}
     */
    status(session, now) {
        let deferred2_0;
        let deferred2_1;
        try {
            var ptr0 = isLikeNone(session) ? 0 : passStringToWasm0(session, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            var len0 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_status(this.__wbg_ptr, ptr0, len0, now);
            deferred2_0 = ret[0];
            deferred2_1 = ret[1];
            return getStringFromWasm0(ret[0], ret[1]);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * The periodic tick.
     * @param {number} now
     * @returns {string}
     */
    tick(now) {
        let deferred2_0;
        let deferred2_1;
        try {
            const ret = wasm.ruleengine_tick(this.__wbg_ptr, now);
            var ptr1 = ret[0];
            var len1 = ret[1];
            if (ret[3]) {
                ptr1 = 0; len1 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred2_0 = ptr1;
            deferred2_1 = len1;
            return getStringFromWasm0(ptr1, len1);
        } finally {
            wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
        }
    }
    /**
     * A tool call the model issued (`inputJson` is the tool input as JSON).
     * @param {string} run_id
     * @param {string} tool_use_id
     * @param {string} name
     * @param {string} input_json
     * @param {number} now
     * @returns {string}
     */
    toolCall(run_id, tool_use_id, name, input_json, now) {
        let deferred6_0;
        let deferred6_1;
        try {
            const ptr0 = passStringToWasm0(run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ptr1 = passStringToWasm0(tool_use_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len1 = WASM_VECTOR_LEN;
            const ptr2 = passStringToWasm0(name, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len2 = WASM_VECTOR_LEN;
            const ptr3 = passStringToWasm0(input_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len3 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_toolCall(this.__wbg_ptr, ptr0, len0, ptr1, len1, ptr2, len2, ptr3, len3, now);
            var ptr5 = ret[0];
            var len5 = ret[1];
            if (ret[3]) {
                ptr5 = 0; len5 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred6_0 = ptr5;
            deferred6_1 = len5;
            return getStringFromWasm0(ptr5, len5);
        } finally {
            wasm.__wbindgen_free(deferred6_0, deferred6_1, 1);
        }
    }
    /**
     * A tool result sent back.
     * @param {string} run_id
     * @param {string} tool_use_id
     * @param {boolean} is_error
     * @param {number} now
     * @returns {string}
     */
    toolResult(run_id, tool_use_id, is_error, now) {
        let deferred4_0;
        let deferred4_1;
        try {
            const ptr0 = passStringToWasm0(run_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len0 = WASM_VECTOR_LEN;
            const ptr1 = passStringToWasm0(tool_use_id, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
            const len1 = WASM_VECTOR_LEN;
            const ret = wasm.ruleengine_toolResult(this.__wbg_ptr, ptr0, len0, ptr1, len1, is_error, now);
            var ptr3 = ret[0];
            var len3 = ret[1];
            if (ret[3]) {
                ptr3 = 0; len3 = 0;
                throw takeFromExternrefTable0(ret[2]);
            }
            deferred4_0 = ptr3;
            deferred4_1 = len3;
            return getStringFromWasm0(ptr3, len3);
        } finally {
            wasm.__wbindgen_free(deferred4_0, deferred4_1, 1);
        }
    }
}
if (Symbol.dispose) RuleEngine.prototype[Symbol.dispose] = RuleEngine.prototype.free;

/**
 * The metric/action catalogue as JSON.
 * @returns {string}
 */
export function rules_catalogue() {
    let deferred1_0;
    let deferred1_1;
    try {
        const ret = wasm.rules_catalogue();
        deferred1_0 = ret[0];
        deferred1_1 = ret[1];
        return getStringFromWasm0(ret[0], ret[1]);
    } finally {
        wasm.__wbindgen_free(deferred1_0, deferred1_1, 1);
    }
}

/**
 * One rule in plain words. Throws an `Error` whose message is the JSON array of errors when the rule is invalid.
 * @param {string} rule_json
 * @returns {string}
 */
export function rules_describe(rule_json) {
    let deferred3_0;
    let deferred3_1;
    try {
        const ptr0 = passStringToWasm0(rule_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.rules_describe(ptr0, len0);
        var ptr2 = ret[0];
        var len2 = ret[1];
        if (ret[3]) {
            ptr2 = 0; len2 = 0;
            throw takeFromExternrefTable0(ret[2]);
        }
        deferred3_0 = ptr2;
        deferred3_1 = len2;
        return getStringFromWasm0(ptr2, len2);
    } finally {
        wasm.__wbindgen_free(deferred3_0, deferred3_1, 1);
    }
}

/**
 * One notification's text and webhook body (`cc_rules::notify`): `{"text", "payload"}` as JSON. Throws on input
 * that is not a JSON object.
 * @param {string} input_json
 * @returns {string}
 */
export function rules_notify_message(input_json) {
    let deferred3_0;
    let deferred3_1;
    try {
        const ptr0 = passStringToWasm0(input_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.rules_notify_message(ptr0, len0);
        var ptr2 = ret[0];
        var len2 = ret[1];
        if (ret[3]) {
            ptr2 = 0; len2 = 0;
            throw takeFromExternrefTable0(ret[2]);
        }
        deferred3_0 = ptr2;
        deferred3_1 = len2;
        return getStringFromWasm0(ptr2, len2);
    } finally {
        wasm.__wbindgen_free(deferred3_0, deferred3_1, 1);
    }
}

/**
 * What a rule's `repeat` means at `value` of its watched metric (JSON: repeat, applies, metric, limit, level,
 * next_at). Throws with the errors JSON array as the message when the rule is invalid.
 * @param {string} rule_json
 * @param {number} value
 * @returns {string}
 */
export function rules_repeat_view(rule_json, value) {
    let deferred3_0;
    let deferred3_1;
    try {
        const ptr0 = passStringToWasm0(rule_json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.rules_repeat_view(ptr0, len0, value);
        var ptr2 = ret[0];
        var len2 = ret[1];
        if (ret[3]) {
            ptr2 = 0; len2 = 0;
            throw takeFromExternrefTable0(ret[2]);
        }
        deferred3_0 = ptr2;
        deferred3_1 = len2;
        return getStringFromWasm0(ptr2, len2);
    } finally {
        wasm.__wbindgen_free(deferred3_0, deferred3_1, 1);
    }
}

/**
 * The builder templates as JSON.
 * @returns {string}
 */
export function rules_templates() {
    let deferred1_0;
    let deferred1_1;
    try {
        const ret = wasm.rules_templates();
        deferred1_0 = ret[0];
        deferred1_1 = ret[1];
        return getStringFromWasm0(ret[0], ret[1]);
    } finally {
        wasm.__wbindgen_free(deferred1_0, deferred1_1, 1);
    }
}

/**
 * Validates a rule set (array, `{"rules": [...]}` or one rule): `{"ok", "errors", "count"}` as JSON.
 * @param {string} json
 * @returns {string}
 */
export function rules_validate(json) {
    let deferred2_0;
    let deferred2_1;
    try {
        const ptr0 = passStringToWasm0(json, wasm.__wbindgen_malloc, wasm.__wbindgen_realloc);
        const len0 = WASM_VECTOR_LEN;
        const ret = wasm.rules_validate(ptr0, len0);
        deferred2_0 = ret[0];
        deferred2_1 = ret[1];
        return getStringFromWasm0(ret[0], ret[1]);
    } finally {
        wasm.__wbindgen_free(deferred2_0, deferred2_1, 1);
    }
}
function __wbg_get_imports() {
    const import0 = {
        __proto__: null,
        __wbg_Error_30c8987f7c2ed4e2: function(arg0, arg1) {
            const ret = Error(getStringFromWasm0(arg0, arg1));
            return ret;
        },
        __wbg___wbindgen_throw_41e9ee4f547fc59a: function(arg0, arg1) {
            throw new Error(getStringFromWasm0(arg0, arg1));
        },
        __wbindgen_init_externref_table: function() {
            const table = wasm.__wbindgen_externrefs;
            const offset = table.grow(4);
            table.set(0, undefined);
            table.set(offset + 0, undefined);
            table.set(offset + 1, null);
            table.set(offset + 2, true);
            table.set(offset + 3, false);
        },
    };
    return {
        __proto__: null,
        "./cc_wasm_bg.js": import0,
    };
}

const RuleEngineFinalization = (typeof FinalizationRegistry === 'undefined')
    ? { register: () => {}, unregister: () => {} }
    : new FinalizationRegistry(ptr => wasm.__wbg_ruleengine_free(ptr, 1));

function getStringFromWasm0(ptr, len) {
    return decodeText(ptr >>> 0, len);
}

let cachedUint8ArrayMemory0 = null;
function getUint8ArrayMemory0() {
    if (cachedUint8ArrayMemory0 === null || cachedUint8ArrayMemory0.byteLength === 0) {
        cachedUint8ArrayMemory0 = new Uint8Array(wasm.memory.buffer);
    }
    return cachedUint8ArrayMemory0;
}

function isLikeNone(x) {
    return x === undefined || x === null;
}

function passStringToWasm0(arg, malloc, realloc) {
    if (realloc === undefined) {
        const buf = cachedTextEncoder.encode(arg);
        const ptr = malloc(buf.length, 1) >>> 0;
        getUint8ArrayMemory0().subarray(ptr, ptr + buf.length).set(buf);
        WASM_VECTOR_LEN = buf.length;
        return ptr;
    }

    let len = arg.length;
    let ptr = malloc(len, 1) >>> 0;

    const mem = getUint8ArrayMemory0();

    let offset = 0;

    for (; offset < len; offset++) {
        const code = arg.charCodeAt(offset);
        if (code > 0x7F) break;
        mem[ptr + offset] = code;
    }
    if (offset !== len) {
        if (offset !== 0) {
            arg = arg.slice(offset);
        }
        ptr = realloc(ptr, len, len = offset + arg.length * 3, 1) >>> 0;
        const view = getUint8ArrayMemory0().subarray(ptr + offset, ptr + len);
        const ret = cachedTextEncoder.encodeInto(arg, view);

        offset += ret.written;
        ptr = realloc(ptr, len, offset, 1) >>> 0;
    }

    WASM_VECTOR_LEN = offset;
    return ptr;
}

function takeFromExternrefTable0(idx) {
    const value = wasm.__wbindgen_externrefs.get(idx);
    wasm.__externref_table_dealloc(idx);
    return value;
}

let cachedTextDecoder = new TextDecoder('utf-8', { ignoreBOM: true, fatal: true });
cachedTextDecoder.decode();
const MAX_SAFARI_DECODE_BYTES = 2146435072;
let numBytesDecoded = 0;
function decodeText(ptr, len) {
    numBytesDecoded += len;
    if (numBytesDecoded >= MAX_SAFARI_DECODE_BYTES) {
        cachedTextDecoder = new TextDecoder('utf-8', { ignoreBOM: true, fatal: true });
        cachedTextDecoder.decode();
        numBytesDecoded = len;
    }
    return cachedTextDecoder.decode(getUint8ArrayMemory0().subarray(ptr, ptr + len));
}

const cachedTextEncoder = new TextEncoder();

if (!('encodeInto' in cachedTextEncoder)) {
    cachedTextEncoder.encodeInto = function (arg, view) {
        const buf = cachedTextEncoder.encode(arg);
        view.set(buf);
        return {
            read: arg.length,
            written: buf.length
        };
    };
}

let WASM_VECTOR_LEN = 0;

let wasmModule, wasmInstance, wasm;
function __wbg_finalize_init(instance, module) {
    wasmInstance = instance;
    wasm = instance.exports;
    wasmModule = module;
    cachedUint8ArrayMemory0 = null;
    wasm.__wbindgen_start();
    return wasm;
}

async function __wbg_load(module, imports) {
    if (typeof Response === 'function' && module instanceof Response) {
        if (!module.ok) {
            throw new Error(`failed to fetch Wasm: ${module.status} ${module.statusText} fetching '${module.url}'`);
        }

        if (typeof WebAssembly.instantiateStreaming === 'function') {
            try {
                return await WebAssembly.instantiateStreaming(module, imports);
            } catch (e) {
                const validResponse = expectedResponseType(module.type);

                if (validResponse && module.headers.get('Content-Type') !== 'application/wasm') {
                    console.warn("`WebAssembly.instantiateStreaming` failed because your server does not serve Wasm with `application/wasm` MIME type. Falling back to `WebAssembly.instantiate` which is slower. Original error:\n", e);

                } else { throw e; }
            }
        }

        const bytes = await module.arrayBuffer();
        return await WebAssembly.instantiate(bytes, imports);
    } else {
        const instance = await WebAssembly.instantiate(module, imports);

        if (instance instanceof WebAssembly.Instance) {
            return { instance, module };
        } else {
            return instance;
        }
    }

    function expectedResponseType(type) {
        switch (type) {
            case 'basic': case 'cors': case 'default': return true;
        }
        return false;
    }
}

function initSync(module) {
    if (wasm !== undefined) return wasm;


    if (module !== undefined) {
        if (Object.getPrototypeOf(module) === Object.prototype) {
            ({module} = module)
        } else {
            console.warn('using deprecated parameters for `initSync()`; pass a single object instead')
        }
    }

    const imports = __wbg_get_imports();
    if (!(module instanceof WebAssembly.Module)) {
        module = new WebAssembly.Module(module);
    }
    const instance = new WebAssembly.Instance(module, imports);
    return __wbg_finalize_init(instance, module);
}

async function __wbg_init(module_or_path) {
    if (wasm !== undefined) return wasm;


    if (module_or_path !== undefined) {
        if (Object.getPrototypeOf(module_or_path) === Object.prototype) {
            ({module_or_path} = module_or_path)
        } else {
            console.warn('using deprecated parameters for the initialization function; pass a single object instead')
        }
    }

    if (module_or_path === undefined) {
        module_or_path = new URL('cc_wasm_bg.wasm', import.meta.url);
    }
    const imports = __wbg_get_imports();

    if (typeof module_or_path === 'string' || (typeof Request === 'function' && module_or_path instanceof Request) || (typeof URL === 'function' && module_or_path instanceof URL)) {
        module_or_path = fetch(module_or_path);
    }

    const { instance, module } = await __wbg_load(await module_or_path, imports);

    return __wbg_finalize_init(instance, module);
}

export { initSync, __wbg_init as default };
