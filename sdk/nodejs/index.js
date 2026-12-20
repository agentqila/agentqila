/**
 * AgentQila SDK for Node.js
 *
 * Uses the Rust core via FFI for high-performance compression.
 * Falls back to a pure-JS implementation if FFI is unavailable.
 *
 * Usage:
 *   const cc = require('context-compiler');
 *   const result = cc.compress("The implementation requires configuration...");
 *   console.log(result); // "The impl requires config..."
 *
 *   // With interceptor
 *   const interceptor = cc.createInterceptor({ level: 'O2', safety: true });
 *   const compressed = interceptor.intercept(toolResult, 'tool', 'read_file');
 */

let ffi = null;
let rustAvailable = false;

try {
  // Try loading Rust shared library
  const path = require('path');
  const os = require('os');

  const libName = os.platform() === 'win32' ? '_core.dll'
    : os.platform() === 'darwin' ? 'lib_core.dylib'
    : 'lib_core.so';

  // Look for the library in common locations
  const searchPaths = [
    path.join(__dirname, '..', '..', 'target', 'release', libName),
    path.join(__dirname, '..', '..', 'target', 'debug', libName),
    path.join(__dirname, 'native', libName),
  ];

  // Note: actual FFI binding requires node-ffi-napi or similar
  // This is a stub showing the API surface
  console.log('[AQ] Rust FFI not yet bound — using JS fallback');
} catch (e) {
  // FFI not available, use JS fallback
}

// ─── Pure JS Fallback Dictionary ─────────────────────────────

const SHORTHAND_MAP = {
  'implementation': 'impl',
  'configuration': 'config',
  'authentication': 'auth',
  'authorization': 'authz',
  'development': 'dev',
  'environment': 'env',
  'function': 'fn',
  'information': 'info',
  'application': 'app',
  'database': 'db',
  'connection': 'conn',
  'documentation': 'docs',
  'production': 'prod',
  'management': 'mgmt',
  'deployment': 'deploy',
  'repository': 'repo',
  'parameter': 'param',
  'parameters': 'params',
  'specification': 'spec',
  'specifications': 'specs',
  'directory': 'dir',
  'temporary': 'tmp',
  'password': 'pwd',
  'certificate': 'cert',
  'administrator': 'admin',
  'dependency': 'dep',
  'dependencies': 'deps',
  'notification': 'notif',
  'middleware': 'mw',
  'infrastructure': 'infra',
  'performance': 'perf',
  'reference': 'ref',
  'description': 'desc',
};

const REVERSE_MAP = {};
for (const [full, short] of Object.entries(SHORTHAND_MAP)) {
  REVERSE_MAP[short] = full;
}

/**
 * Compress text using shorthand replacements.
 * @param {string} text - Input text
 * @returns {string} Compressed text
 */
function compress(text) {
  if (!text) return text;
  let result = text;
  for (const [full, short] of Object.entries(SHORTHAND_MAP)) {
    const regex = new RegExp(`\\b${full}\\b`, 'gi');
    result = result.replace(regex, short);
  }
  return result;
}

/**
 * Decompress text by expanding shorthand back to full words.
 * @param {string} text - Compressed text
 * @returns {string} Expanded text
 */
function decompress(text) {
  if (!text) return text;
  let result = text;
  // Sort by length descending to avoid substring conflicts
  const sorted = Object.entries(REVERSE_MAP).sort((a, b) => b[0].length - a[0].length);
  for (const [short, full] of sorted) {
    const regex = new RegExp(`\\b${short}\\b`, 'g');
    result = result.replace(regex, full);
  }
  return result;
}

/**
 * Estimate token count for text.
 * @param {string} text - Input text
 * @returns {number} Estimated token count
 */
function estimateTokens(text) {
  if (!text) return 0;
  return Math.ceil(text.length / 4);
}

/**
 * Create an interceptor instance.
 * @param {Object} options - Configuration options
 * @returns {Object} Interceptor instance
 */
function createInterceptor(options = {}) {
  const config = {
    level: options.level || 'O2',
    safety: options.safety !== false,
    dictCompress: options.dictCompress !== false,
    shorthand: options.shorthand !== false,
    ...options,
  };

  let totalInput = 0;
  let totalOutput = 0;
  let callCount = 0;

  return {
    /**
     * Intercept and compress a value.
     * @param {string} value - Content to compress
     * @param {string} source - Source type (tool, llm_call, rag)
     * @param {string} name - Source name
     * @returns {Object} { compressed, inputTokens, outputTokens, savings }
     */
    intercept(value, source = 'tool', name = '') {
      const text = typeof value === 'string' ? value : JSON.stringify(value, null, 2);
      const inputTokens = estimateTokens(text);

      let compressed = text;
      if (config.shorthand) {
        compressed = compress(compressed);
      }

      const outputTokens = estimateTokens(compressed);
      totalInput += inputTokens;
      totalOutput += outputTokens;
      callCount++;

      return {
        compressed,
        inputTokens,
        outputTokens,
        savings: inputTokens > 0 ? Math.round((1 - outputTokens / inputTokens) * 100) : 0,
        source,
        name,
      };
    },

    /** Get cumulative stats. */
    stats() {
      return {
        calls: callCount,
        totalInput,
        totalOutput,
        totalSaved: totalInput - totalOutput,
        savingsPct: totalInput > 0 ? Math.round((1 - totalOutput / totalInput) * 100) : 0,
      };
    },

    /** Decompress text. */
    decompress,
  };
}

module.exports = {
  compress,
  decompress,
  estimateTokens,
  createInterceptor,
  rustAvailable,
  SHORTHAND_MAP,
};
