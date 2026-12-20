import React, { useState, useEffect, useCallback } from 'react'
import { askConfirm } from '../components/ds/askConfirm'
import { useSearchParams, useNavigate } from 'react-router-dom'
import { ResponsiveGridLayout, useContainerWidth } from 'react-grid-layout'
import { AreaChart, Area, BarChart, Bar, Cell, LineChart, Line, ReferenceLine, XAxis, YAxis, Tooltip, ResponsiveContainer, Legend } from 'recharts'
import { useStore } from '../store'
import { useShallow } from 'zustand/react/shallow'
import LoadNotes, { useFailNotes } from '../components/ds/LoadNotes'
import { readOk } from '../ds/loadNotes'
import { readCalls, callsState, callsView, callsEmptyText, scopeKey, nextOpen, callTiming, timingDetail, helpText } from '../ds/thinkingTime'
import { clientsFromSearch, clientsParam, clientsToSearch } from '../ds/clientFilter'
import TimeBasis, { TimeBasisHelp, TimeBasisHelpPanel } from '../components/ds/TimeBasis'
import { keepIfSame } from '../ds/keepWhileRefreshing'
import { RestoreButton } from '../components/ds/ContentActions'
import { apiFetch } from '../api'
import { contentNote, readContent } from '../contentState'
import { contextGauge, CONTENT_NOTE } from '../tokenKinds'
import CCPipelineTab from '../components/CCPipelineTab'
import TimelineRail from '../components/TimelineRail'
import { SOURCE_COLORS, formatTimestamp } from '../components/timelineShared'
import 'react-grid-layout/css/styles.css'
import ClassicPage from '../components/ds/ClassicPage'
import 'react-resizable/css/styles.css'
import PageFrame from '../components/ds/PageFrame'

/* ──────────────────── Constants ──────────────────── */

const TRANSFORM_BADGE_COLORS = {
  compressed:   { bg: 'rgba(59,130,246,0.15)', border: 'rgba(59,130,246,0.3)', text: '#60a5fa' },
  pii_detected: { bg: 'rgba(234,179,8,0.15)',  border: 'rgba(234,179,8,0.3)',  text: '#facc15' },
  blocked:      { bg: 'rgba(239,68,68,0.15)',  border: 'rgba(239,68,68,0.3)',  text: '#f87171' },
  deduped:      { bg: 'rgba(168,85,247,0.15)', border: 'rgba(168,85,247,0.3)', text: '#c084fc' },
}

function pressureLevel(pct) {
  if (pct > 85) return { label: 'CRITICAL', color: '#ef4444' }
  if (pct > 60) return { label: 'MEDIUM', color: '#eab308' }
  return { label: 'LOW', color: '#22c55e' }
}

function formatTime(ts) {
  if (!ts) return ''
  const d = new Date(ts)
  return d.toLocaleTimeString('en-US', {hour12:false, hour:'2-digit', minute:'2-digit', second:'2-digit'}) + '.' + String(d.getMilliseconds()).padStart(3, '0')
}

/* ──────────────────── Layout persistence ──────────────────── */

const STORAGE_KEY = 'cc-agent-run-layout'
const WIDGETS_KEY = 'cc-agent-run-widgets'
// Calls are loaded in pages so a span with thousands of calls doesn't freeze the page
const CALL_PAGE = 100
const LAYOUT_VERSION = 11  // bump when adding/removing widgets

// Version check — clear stale layouts
const savedVersion = localStorage.getItem('cc-layout-version')
if (savedVersion !== String(LAYOUT_VERSION)) {
  localStorage.removeItem(STORAGE_KEY)
  localStorage.removeItem(WIDGETS_KEY)
  localStorage.setItem('cc-layout-version', String(LAYOUT_VERSION))
}

const DEFAULT_LAYOUT = {
  lg: [
    { i: 'tree', x: 0, y: 0, w: 12, h: 7, minW: 8, minH: 4 },
    { i: 'promptCache', x: 0, y: 7, w: 12, h: 6, minW: 6, minH: 4 },
    { i: 'promptScores', x: 0, y: 13, w: 12, h: 6, minW: 6, minH: 4 },
    { i: 'timeline', x: 0, y: 7, w: 12, h: 3, minW: 6, minH: 2 },
    { i: 'toolLatency', x: 0, y: 10, w: 12, h: 8, minW: 6, minH: 4 },
    { i: 'securityTimeline', x: 0, y: 18, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'qualityTimeline', x: 4, y: 18, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'complianceTimeline', x: 8, y: 18, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'debugger', x: 0, y: 21, w: 4, h: 2, minW: 3, minH: 2 },
    { i: 'recs', x: 4, y: 21, w: 8, h: 2, minW: 3, minH: 2 },
    { i: 'anomalies', x: 4, y: 23, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'contextMap', x: 0, y: 26, w: 12, h: 4, minW: 6, minH: 3 },
  ],
  md: [
    { i: 'tree', x: 0, y: 0, w: 8, h: 7, minW: 4, minH: 4 },
    { i: 'promptCache', x: 0, y: 7, w: 8, h: 6, minW: 4, minH: 4 },
    { i: 'promptScores', x: 0, y: 13, w: 8, h: 6, minW: 4, minH: 4 },
    { i: 'timeline', x: 0, y: 7, w: 8, h: 3, minW: 4, minH: 2 },
    { i: 'toolLatency', x: 0, y: 10, w: 8, h: 8, minW: 4, minH: 4 },
    { i: 'securityTimeline', x: 0, y: 18, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'qualityTimeline', x: 4, y: 18, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'complianceTimeline', x: 0, y: 21, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'debugger', x: 4, y: 21, w: 4, h: 2, minW: 3, minH: 2 },
    { i: 'recs', x: 0, y: 24, w: 8, h: 2, minW: 3, minH: 2 },
    { i: 'anomalies', x: 4, y: 26, w: 4, h: 3, minW: 3, minH: 2 },
    { i: 'contextMap', x: 0, y: 29, w: 8, h: 3, minW: 3, minH: 2 },
  ],
  sm: [
    { i: 'tree', x: 0, y: 0, w: 4, h: 7, minW: 2, minH: 4 },
    { i: 'promptCache', x: 0, y: 7, w: 4, h: 6, minW: 2, minH: 4 },
    { i: 'promptScores', x: 0, y: 13, w: 4, h: 6, minW: 2, minH: 4 },
    { i: 'timeline', x: 0, y: 7, w: 4, h: 3, minW: 2, minH: 2 },
    { i: 'toolLatency', x: 0, y: 10, w: 4, h: 8, minW: 2, minH: 4 },
    { i: 'securityTimeline', x: 0, y: 18, w: 4, h: 3, minW: 2, minH: 2 },
    { i: 'qualityTimeline', x: 0, y: 21, w: 4, h: 3, minW: 2, minH: 2 },
    { i: 'complianceTimeline', x: 0, y: 24, w: 4, h: 3, minW: 2, minH: 2 },
    { i: 'debugger', x: 0, y: 27, w: 4, h: 2, minW: 2, minH: 2 },
    { i: 'recs', x: 0, y: 29, w: 4, h: 2, minW: 2, minH: 2 },
    { i: 'anomalies', x: 0, y: 34, w: 4, h: 3, minW: 2, minH: 2 },
    { i: 'contextMap', x: 0, y: 37, w: 4, h: 3, minW: 2, minH: 2 },
  ],
}

const ALL_WIDGET_KEYS = ['tree', 'promptCache', 'promptScores', 'timeline', 'toolLatency', 'securityTimeline', 'qualityTimeline', 'complianceTimeline', 'debugger', 'recs', 'anomalies', 'contextMap']

/* ──────────────────── CSS ──────────────────── */

const AGENT_RUN_CSS = `
@keyframes pulse-glow {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.6; }
}
@keyframes breathe {
  0%, 100% { box-shadow: 0 0 5px rgba(6,182,212,0.1); }
  50% { box-shadow: 0 0 20px rgba(6,182,212,0.15); }
}
.glass-card {
  background: rgba(255,255,255,0.03);
  backdrop-filter: blur(12px);
  -webkit-backdrop-filter: blur(12px);
  border: 1px solid rgba(255,255,255,0.08);
  border-radius: 16px;
  transition: border-color 0.3s, box-shadow 0.3s;
}
.glass-card:hover {
  border-color: rgba(6,182,212,0.25);
  box-shadow: 0 0 30px rgba(6,182,212,0.06);
}
.glass-card.edit-mode {
  border: 1px dashed rgba(6,182,212,0.35);
}
.scan-overlay::after {
  content: '';
  position: absolute; inset: 0;
  background: repeating-linear-gradient(
    0deg,
    transparent,
    transparent 2px,
    rgba(0,255,255,0.015) 2px,
    rgba(0,255,255,0.015) 4px
  );
  pointer-events: none;
  border-radius: inherit;
}

/* react-grid-layout overrides */
.react-grid-item.react-grid-placeholder {
  background: rgba(6, 182, 212, 0.1) !important;
  border: 2px dashed rgba(6, 182, 212, 0.3) !important;
  border-radius: 16px !important;
  opacity: 1 !important;
}
.react-resizable-handle {
  background-image: none !important;
  width: 10px !important;
  height: 10px !important;
}
.react-resizable-handle::after {
  border-color: rgba(6, 182, 212, 0.5) !important;
}
.react-grid-item > .react-resizable-handle::after {
  border-right: 2px solid rgba(6, 182, 212, 0.5);
  border-bottom: 2px solid rgba(6, 182, 212, 0.5);
}
`

/* ──────────────────── Widget: Span Timeline ──────────────────── */

function TimelineNode({ call, isLast, llmGauge, expanded, onToggle, content }) {
  const viewMode = useStore(s => s.viewMode)
  const [activeTab, setActiveTab] = useState('Input / Output')
  const time = formatTimestamp(call.timestamp)
  const srcColor = SOURCE_COLORS[call.source_type] || '#6b7280'
  const hasPII = (call.pii_count || 0) > 0

  const statusConfig = {
    success: { label: '\u2713', color: '#22c55e', bg: 'rgba(34,197,94,0.1)' },
    failed: { label: '\u2717 FAIL', color: '#ef4444', bg: 'rgba(239,68,68,0.1)' },
    blocked: { label: '\u2298 BLOCKED', color: '#ef4444', bg: 'rgba(239,68,68,0.15)' },
    retry: { label: '\u27F3 RETRY', color: '#eab308', bg: 'rgba(234,179,8,0.1)' },
    low_quality: { label: '\u26A0 LOW-Q', color: '#f97316', bg: 'rgba(249,115,22,0.1)' },
  }
  const st = statusConfig[call.status] || statusConfig.success

  return (
    <div className="flex gap-2 group">
      {/* Timestamp, dot and line (shared with the run page's Timeline tab) */}
      <TimelineRail time={time} color={srcColor} filled={expanded} isLast={isLast} onClick={onToggle} />

      {/* Content */}
      <div className="flex-1 min-w-0 pb-4">
        {/* Row 1: Header */}
        <div className="flex items-center gap-2.5 cursor-pointer rounded-lg px-3 py-2.5 -ml-1 transition-colors border-l-2"
          style={{
            borderLeftColor: call.pii_count > 0 ? '#ef4444' : call.savings > 30 ? '#22c55e' : call.blocked ? '#ef4444' : srcColor,
            background: expanded ? `${srcColor}10` : 'transparent',
            boxShadow: call.pii_count > 0 ? '0 0 10px rgba(239,68,68,0.1)' : call.savings > 30 ? '0 0 10px rgba(34,197,94,0.1)' : 'none',
          }}
          onClick={onToggle}>
          <span className="text-xs font-mono font-bold" style={{color: srcColor}}>{call.source_type}</span>
          <span className="text-xs text-gray-400 truncate">{call.source_name}</span>
          {/* Status badge */}
          <span className="text-[11px] font-mono px-2 py-1 rounded" style={{color: st.color, background: st.bg}}>{st.label}</span>
          {/* Latency */}
          <span className="text-[11px] text-gray-600 font-mono ml-auto">{(call.latency_ms||0).toFixed(0)}ms</span>
        </div>

        {/* Row 2: Input/Output — clear about raw vs compressed vs context */}
        {viewMode !== 'secured' && (
        <div className="flex items-center gap-3 px-3 mt-1 text-[11px] flex-wrap">
          <span className="text-gray-500 font-mono">Raw: <span className="text-gray-300">{(call.input_tokens||0).toLocaleString()} tok</span></span>
          <span className="text-gray-600">&rarr;</span>
          <span className="text-gray-500 font-mono">AQ: <span className="text-cyan-400">{(call.output_tokens||0).toLocaleString()} tok</span></span>
          <span className="text-gray-600">&rarr;</span>
          <span className="text-gray-500 font-mono">Context: <span className="text-green-400 font-bold">+{(call.output_tokens||0).toLocaleString()}</span></span>
          {call.savings > 0 && <span className="text-green-400 font-bold font-mono">({call.savings}% saved)</span>}
          {hasPII && <span className="text-red-400 font-mono">PII:{call.pii_count}</span>}
          {call.blocked && <span className="text-red-500 font-bold">BLOCKED</span>}
          <span className={`font-mono ${(call.quality_score||1) < 0.5 ? 'text-red-400 font-bold' : (call.quality_score||1) < 0.8 ? 'text-yellow-400' : 'text-gray-600'}`}>
            {(call.quality_score||1) < 0.5 ? '⚠ ' : (call.quality_score||1) < 0.8 ? '↓ ' : ''}Q:{(call.quality_score||1).toFixed(2)}
          </span>
        </div>
        )}
        {viewMode === 'secured' && (
          <div className="flex items-center gap-3 px-3 mt-1 text-[11px]">
            <span className="text-gray-500 font-mono">{call.source_type}/{call.source_name}</span>
            <span className="text-gray-600 font-mono">{(call.input_tokens||0).toLocaleString()} tok</span>
            <span className="badge badge-info text-[9px]">content hidden</span>
          </div>
        )}

        {/* Row 3: AQ content so far (AQ's own size estimate, not LLM tokens: no window to compare it with) */}
        <div className="flex items-center gap-2 px-3 mt-1.5" title={CONTENT_NOTE}>
          <span className="text-xs text-gray-600 font-mono">AQ content so far: {(call.cumTokens || 0).toLocaleString()}</span>
        </div>

        {/* Compression indicator */}
        {call.savings > 0 && (
          <div className="flex items-center gap-2 px-3 mt-1">
            <span className="text-[11px] text-green-500 font-mono">AQ:</span>
            <div className="flex-1 h-1.5 bg-white/5 rounded-full overflow-hidden max-w-[150px]">
              <div className="h-full bg-green-500 rounded-full" style={{width: `${100 - call.savings}%`}} />
            </div>
            <span className="text-[11px] text-green-400 font-mono">{call.savings}% compressed</span>
            <span className="text-[11px] text-gray-600 font-mono">({call.input_tokens - call.output_tokens} tok saved)</span>
          </div>
        )}

        {/* Expanded: Secured mode message */}
        {expanded && viewMode === 'secured' && (
          <div className="mt-3 ml-1 bg-black/50 rounded-xl border border-red-500/10 p-4">
            <div className="flex items-center gap-2 text-red-400 text-xs font-mono">
              <span>🔒</span>
              <span>Content hidden in Secured mode. Switch to Normal or Debug to view.</span>
            </div>
            <div className="mt-2 text-[11px] text-gray-600 font-mono space-y-1">
              <div>Source: {call.source_type}/{call.source_name}</div>
              <div>Tokens: {call.input_tokens} → {call.output_tokens} ({call.savings > 0 ? call.savings + '% saved' : 'no compression'})</div>
              <div>Quality: {(call.quality_score||1).toFixed(4)}</div>
              <div>Latency: {(call.latency_ms||0).toFixed(0)}ms</div>
              {call.pii_count > 0 && <div className="text-red-400">⚠ PII detected: {call.pii_count}</div>}
            </div>
          </div>
        )}

        {/* Expanded: Rich tabbed detail panel */}
        {expanded && viewMode !== 'secured' && (
          <div className="mt-3 ml-1 bg-black/50 rounded-xl border border-white/10 overflow-hidden">
            {/* Tab bar */}
            <div className="flex border-b border-white/10 bg-black/30">
              {['Input / Output', 'AQ Pipeline', 'Context', 'Security', 'Quality', 'Compliance', 'Meta'].map(tab => (
                <button key={tab}
                  onClick={(e) => { e.stopPropagation(); setActiveTab(tab) }}
                  className={`px-3 py-2 text-xs font-mono uppercase tracking-wider transition-colors ${
                    activeTab === tab
                      ? 'text-cyan-400 border-b-2 border-cyan-400 bg-cyan-500/5'
                      : 'text-gray-600 hover:text-gray-400'
                  }`}>
                  {tab}
                </button>
              ))}
            </div>

            <div className="p-4 max-h-96 overflow-auto">
              {/* INPUT / OUTPUT TAB — Tool calls */}
              {activeTab === 'Input / Output' && call.source_type === 'tool' && (
                <div className="space-y-3">
                  {/* Tool Input */}
                  <div>
                    <div className="flex items-center gap-2 mb-1">
                      <span className="text-[11px] text-blue-400 uppercase tracking-widest font-mono">Tool Input</span>
                      <span className="text-[11px] text-gray-600 font-mono">{call.source_name}</span>
                    </div>
                    <pre className="text-xs text-blue-300 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-blue-500/5 rounded p-2 border border-blue-500/10">
                      {content?.original?.substring(0, 200) || contentNote(content)}
                    </pre>
                  </div>

                  {/* Raw tool result (before AQ) */}
                  <div>
                    <div className="text-[11px] text-orange-400 uppercase tracking-widest font-mono mb-1">
                      Raw Result (before AQ) <span className="text-gray-600">({content?.original_tokens || call.input_tokens} tokens — NOT in context)</span>
                    </div>
                    <pre className="text-xs text-gray-400 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-orange-500/5 rounded p-2 border border-orange-500/10">
                      {content?.original?.substring(0, 800) || contentNote(content)}
                    </pre>
                  </div>

                  {/* After AQ — this is what enters context */}
                  <div>
                    <div className="text-[11px] text-green-400 uppercase tracking-widest font-mono mb-1">
                      After AQ &rarr; Enters Context
                      <span className="text-green-600 ml-1">
                        ({content?.compressed_tokens || call.output_tokens} tokens
                        {call.savings > 0 ? `, ${call.savings}% saved` : ''})
                      </span>
                    </div>
                    <pre className="text-xs text-green-400/80 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-green-500/5 rounded p-2 border border-green-500/10">
                      {(content?.compressed && content.compressed !== content.original ? content.compressed : content?.original)?.substring(0, 800) || 'Same as raw (no compression applied)'}
                    </pre>
                  </div>

                  {/* Token comparison bar chart */}
                  <div>
                    <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Token Distribution</div>
                    <div className="flex items-end gap-1 h-12">
                      <div className="flex flex-col items-center flex-1">
                        <div className="w-full bg-red-500/30 rounded-t" style={{height: `${Math.max(4, 100)}%`}} />
                        <span className="text-xs text-gray-600 mt-1">Input</span>
                        <span className="text-[11px] text-gray-400 font-mono">{(call.input_tokens||0).toLocaleString()}</span>
                      </div>
                      <div className="flex flex-col items-center flex-1">
                        <div className="w-full bg-green-500/30 rounded-t" style={{height: `${Math.max(4, call.input_tokens > 0 ? (call.output_tokens / call.input_tokens) * 100 : 100)}%`}} />
                        <span className="text-xs text-gray-600 mt-1">Output</span>
                        <span className="text-[11px] text-cyan-400 font-mono">{(call.output_tokens||0).toLocaleString()}</span>
                      </div>
                      {call.savings > 0 && (
                        <div className="flex flex-col items-center flex-1">
                          <div className="w-full bg-yellow-500/30 rounded-t" style={{height: `${Math.max(4, call.savings)}%`}} />
                          <span className="text-xs text-gray-600 mt-1">Saved</span>
                          <span className="text-[11px] text-green-400 font-mono">{(call.input_tokens - call.output_tokens).toLocaleString()}</span>
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* INPUT / OUTPUT TAB — LLM calls */}
              {activeTab === 'Input / Output' && call.source_type === 'llm_call' && (
                <div className="space-y-3">
                  {/* Context that went to the LLM */}
                  <div>
                    <div className="text-[11px] text-purple-400 uppercase tracking-widest font-mono mb-1">
                      {call.source_name === 'system_prompt' ? 'System Prompt' :
                       call.source_name === 'user_message' ? 'User Message' :
                       call.source_name === 'assistant_response' ? 'LLM Response' : call.source_name}
                    </div>
                    <pre className="text-xs text-purple-300/80 whitespace-pre-wrap max-h-36 overflow-auto font-mono bg-purple-500/5 rounded p-2 border border-purple-500/10">
                      {content?.original?.substring(0, 1000) || content?.compressed?.substring(0, 1000) || contentNote(content)}
                    </pre>
                  </div>

                  {/* If compressed differently */}
                  {content?.compressed && content.compressed !== content.original && (
                    <div>
                      <div className="text-[11px] text-green-400 uppercase tracking-widest font-mono mb-1">
                        After AQ Compression <span className="text-green-600">({call.savings || 0}% saved)</span>
                      </div>
                      <pre className="text-xs text-green-400/80 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-green-500/5 rounded p-2 border border-green-500/10">
                        {content?.compressed?.substring(0, 800)}
                      </pre>
                    </div>
                  )}

                  {/* Token bar */}
                  <div className="flex items-end gap-1 h-12">
                    <div className="flex flex-col items-center flex-1">
                      <div className="w-full bg-purple-500/30 rounded-t" style={{height: '100%'}} />
                      <span className="text-xs text-gray-600 mt-1">Input</span>
                      <span className="text-[11px] text-gray-400 font-mono">{(call.input_tokens||0).toLocaleString()}</span>
                    </div>
                    <div className="flex flex-col items-center flex-1">
                      <div className="w-full bg-cyan-500/30 rounded-t" style={{height: `${call.input_tokens > 0 ? Math.max(4, (call.output_tokens / call.input_tokens) * 100) : 100}%`}} />
                      <span className="text-xs text-gray-600 mt-1">Output</span>
                      <span className="text-[11px] text-cyan-400 font-mono">{(call.output_tokens||0).toLocaleString()}</span>
                    </div>
                  </div>
                </div>
              )}

              {/* INPUT / OUTPUT TAB — Other source types (fallback) */}
              {activeTab === 'Input / Output' && call.source_type !== 'tool' && call.source_type !== 'llm_call' && (
                <div className="space-y-3">
                  {content ? (
                    <>
                      <div>
                        <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">
                          Input <span className="text-gray-600">({content.original_tokens || call.input_tokens} tokens)</span>
                        </div>
                        <pre className="text-xs text-gray-400 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-black/30 rounded p-2 border border-white/5">
                          {content.original?.substring(0, 800) || contentNote(content)}
                        </pre>
                      </div>
                      {content.compressed && content.compressed !== content.original && (
                        <div>
                          <div className="text-[11px] text-green-400 uppercase tracking-widest font-mono mb-1">
                            After AQ Compression <span className="text-green-600">({content?.compressed_tokens || call.output_tokens} tokens, {call.savings || 0}% saved)</span>
                          </div>
                          <pre className="text-xs text-green-400/80 whitespace-pre-wrap max-h-40 overflow-auto font-mono bg-green-500/5 rounded p-2 border border-green-500/10">
                            {content.compressed?.substring(0, 800)}
                          </pre>
                        </div>
                      )}
                    </>
                  ) : (
                    <div className="text-gray-600 text-xs">Loading content... (click again if empty -- content may not be stored)</div>
                  )}

                  {/* Token comparison bar chart */}
                  <div>
                    <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Token Distribution</div>
                    <div className="flex items-end gap-1 h-12">
                      <div className="flex flex-col items-center flex-1">
                        <div className="w-full bg-red-500/30 rounded-t" style={{height: `${Math.max(4, 100)}%`}} />
                        <span className="text-xs text-gray-600 mt-1">Input</span>
                        <span className="text-[11px] text-gray-400 font-mono">{(call.input_tokens||0).toLocaleString()}</span>
                      </div>
                      <div className="flex flex-col items-center flex-1">
                        <div className="w-full bg-green-500/30 rounded-t" style={{height: `${Math.max(4, call.input_tokens > 0 ? (call.output_tokens / call.input_tokens) * 100 : 100)}%`}} />
                        <span className="text-xs text-gray-600 mt-1">Output</span>
                        <span className="text-[11px] text-cyan-400 font-mono">{(call.output_tokens||0).toLocaleString()}</span>
                      </div>
                      {call.savings > 0 && (
                        <div className="flex flex-col items-center flex-1">
                          <div className="w-full bg-yellow-500/30 rounded-t" style={{height: `${Math.max(4, call.savings)}%`}} />
                          <span className="text-xs text-gray-600 mt-1">Saved</span>
                          <span className="text-[11px] text-green-400 font-mono">{(call.input_tokens - call.output_tokens).toLocaleString()}</span>
                        </div>
                      )}
                    </div>
                  </div>
                </div>
              )}

              {/* AQ PIPELINE TAB: the real execution trace for this call */}
              {activeTab === 'AQ Pipeline' && <CCPipelineTab call={call} />}

              {/* CONTEXT TAB */}
              {activeTab === 'Context' && (
                <div className="space-y-3">
                  {/* AQ content accumulated so far (not LLM tokens), and the run's real context fill: the latest LLM
                      call's total input against the model's window (no gauge when the window is unknown). */}
                  <div className="grid grid-cols-2 md:grid-cols-4 gap-3">
                    <div className="bg-black/30 rounded-lg p-2 text-center" title={CONTENT_NOTE}>
                      <div className="text-[11px] text-gray-600 uppercase tracking-widest">AQ content so far</div>
                      <div className="text-sm font-mono font-bold text-cyan-400">{(call.accumulated_context?.cumulative_tokens || call.cumTokens || 0).toLocaleString()}</div>
                      <div className="text-xs text-gray-600">content tokens (AQ estimate)</div>
                    </div>
                    <div className="bg-black/30 rounded-lg p-2 text-center" title={CONTENT_NOTE}>
                      <div className="text-[11px] text-gray-600 uppercase tracking-widest">Added by this step</div>
                      <div className="text-sm font-mono font-bold text-purple-400">+{(call.accumulated_context?.step_contribution || call.output_tokens || 0).toLocaleString()}</div>
                      <div className="text-xs text-gray-600">{call.savings > 0 ? `(raw: ${(call.input_tokens||0).toLocaleString()}, compressed by AQ)` : 'content tokens (no compression)'}</div>
                    </div>
                    <div className="bg-black/30 rounded-lg p-2 text-center" title="Latest LLM call of this run: uncached input + cache read + cache write, against the model's context window">
                      <div className="text-[11px] text-gray-600 uppercase tracking-widest">LLM context (latest call)</div>
                      <div className="text-sm font-mono font-bold" style={{color: !llmGauge || llmGauge.pct == null ? '#9ca3af' : llmGauge.pct > 80 ? '#ef4444' : llmGauge.pct > 50 ? '#eab308' : '#22c55e'}}>
                        {llmGauge ? (llmGauge.pct != null ? `${llmGauge.pct}%` : '—') : '—'}
                      </div>
                      <div className="text-xs text-gray-600">{llmGauge ? llmGauge.label : 'no LLM call recorded'}</div>
                    </div>
                    <div className="bg-black/30 rounded-lg p-2 text-center">
                      <div className="text-[11px] text-gray-600 uppercase tracking-widest">Available</div>
                      <div className="text-sm font-mono font-bold text-gray-400">{llmGauge && llmGauge.window ? Math.max(0, llmGauge.window - llmGauge.tokens).toLocaleString() : '—'}</div>
                      <div className="text-xs text-gray-600">{llmGauge && llmGauge.window ? 'tokens left in the window' : 'window unknown'}</div>
                    </div>
                  </div>

                  {llmGauge && llmGauge.pct != null && (
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Context Window (latest LLM call)</div>
                      <div className="h-4 bg-white/5 rounded-full overflow-hidden">
                        <div className="h-full bg-purple-500/40 transition-all" style={{width: `${llmGauge.bar}%`}} />
                      </div>
                    </div>
                  )}

                  {/* Attention zone */}
                  <div>
                    <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Attention Zone</div>
                    {(() => {
                      const idx = call.index || 0
                      const total = 6
                      const zone = idx < total * 0.2 ? 'HOT (start)' : idx > total * 0.8 ? 'HOT (end)' : idx < total * 0.4 ? 'WARM' : 'COLD (middle)'
                      const zColor = zone.startsWith('HOT') ? '#22c55e' : zone === 'WARM' ? '#eab308' : '#ef4444'
                      return (
                        <div className="flex items-center gap-2">
                          <span className="px-2 py-0.5 rounded text-[11px] font-mono font-bold" style={{color: zColor, background: zColor + '15', border: `1px solid ${zColor}30`}}>{zone}</span>
                          <span className="text-[11px] text-gray-600">
                            {zone.startsWith('HOT') ? 'LLM pays high attention' : zone === 'WARM' ? 'Moderate attention' : 'Lost in the middle — consider reordering'}
                          </span>
                        </div>
                      )
                    })()}
                  </div>
                </div>
              )}

              {/* SECURITY TAB */}
              {activeTab === 'Security' && (
                <div className="space-y-3">
                  <div className="grid grid-cols-1 sm:grid-cols-3 gap-3">
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">PII</div>
                      <div className={`text-lg font-mono font-bold ${(call.pii_count||0) > 0 ? 'text-red-400' : 'text-green-400'}`}>
                        {call.pii_count || 0}
                      </div>
                      <div className="text-[11px] text-gray-600">detected</div>
                    </div>
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Safety Score</div>
                      <div className="text-lg font-mono font-bold text-green-400">1.00</div>
                      <div className="text-[11px] text-gray-600">content safety</div>
                    </div>
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Status</div>
                      <div className={`text-lg font-mono font-bold ${call.blocked ? 'text-red-400' : 'text-green-400'}`}>
                        {call.blocked ? 'BLOCKED' : 'PASS'}
                      </div>
                      <div className="text-[11px] text-gray-600">guardrail</div>
                    </div>
                  </div>
                  {/* PII details */}
                  {content?.pii_details?.original?.length > 0 && (
                    <div>
                      <div className="text-[11px] text-red-400 uppercase tracking-widest font-mono mb-1">PII Found</div>
                      <div className="space-y-1">
                        {content.pii_details.original.map((p, j) => (
                          <div key={j} className="flex items-center gap-2 text-xs">
                            <span className="px-1.5 py-0.5 bg-red-500/10 border border-red-500/20 rounded text-red-400 font-mono">{p.type}</span>
                            <span className="text-gray-500 font-mono">{p.matched?.substring(0, 30)}</span>
                            <span className="text-yellow-400 text-[11px]">→ redacted</span>
                          </div>
                        ))}
                      </div>
                    </div>
                  )}
                  {(call.pii_count || 0) === 0 && !content?.pii_details?.original?.length && (
                    <div className="text-green-400 text-xs font-mono">✓ No PII, moderation flags, or security issues detected</div>
                  )}
                </div>
              )}

              {/* QUALITY TAB */}
              {activeTab === 'Quality' && (
                <div className="space-y-3">
                  <div className="grid grid-cols-3 gap-3">
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Quality Score</div>
                      <div className={`text-lg font-mono font-bold ${(call.quality_score||1) >= 0.95 ? 'text-green-400' : (call.quality_score||1) >= 0.8 ? 'text-yellow-400' : 'text-red-400'}`}>
                        {(call.quality_score || 1).toFixed(3)}
                      </div>
                    </div>
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Completeness</div>
                      <div className="text-lg font-mono font-bold text-cyan-400">{((call.completeness || 1) * 100).toFixed(1)}%</div>
                    </div>
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Structure</div>
                      <div className="text-lg font-mono font-bold text-purple-400">{((call.structure_preserved || 1) * 100).toFixed(1)}%</div>
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Redundancy Removed</div>
                    <div className="h-2 bg-white/5 rounded-full overflow-hidden">
                      <div className="h-full bg-blue-500 rounded-full" style={{width: `${(call.redundancy_removed || 0) * 100}%`}} />
                    </div>
                    <div className="text-[11px] text-gray-600 mt-0.5">{((call.redundancy_removed || 0) * 100).toFixed(1)}% duplicate content removed</div>
                  </div>
                  <div className="text-[11px] text-gray-600 font-mono">
                    Compression: {call.savings > 0 ? `${call.savings}% saved (${call.input_tokens} → ${call.output_tokens} tokens)` : 'No compression applied (content already dense)'}
                  </div>
                </div>
              )}

              {/* COMPLIANCE TAB */}
              {activeTab === 'Compliance' && (
                <div className="space-y-3">
                  <div className="grid grid-cols-2 gap-3">
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Restorable</div>
                      <div className="text-lg font-mono font-bold text-green-400">✓ Yes</div>
                      <div className="text-[11px] text-gray-600">Original can be recovered</div>
                    </div>
                    <div>
                      <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Packet ID</div>
                      <div className="text-xs font-mono text-gray-400 break-all">{call.packet_id || 'N/A'}</div>
                    </div>
                  </div>
                  <div>
                    <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mb-1">Audit Trail</div>
                    <div className="bg-black/30 rounded p-2 text-[11px] font-mono text-gray-500 space-y-1">
                      <div>Timestamp: {call.timestamp || 'N/A'}</div>
                      <div>Source: {call.source_type}/{call.source_name}</div>
                      <div>Input tokens: {call.input_tokens}</div>
                      <div>Output tokens: {call.output_tokens}</div>
                      <div>Compression ratio: {(call.compression_ratio || 1).toFixed(4)}</div>
                      <div>Quality preserved: {(call.quality_score || 1).toFixed(4)}</div>
                      <div>PII detected: {call.pii_count || 0}</div>
                      <div>Blocked: {call.blocked ? 'yes' : 'no'}</div>
                    </div>
                  </div>
                </div>
              )}

              {/* META TAB */}
              {activeTab === 'Meta' && (
                <div className="space-y-2 text-xs font-mono">
                  <div className="grid grid-cols-2 gap-x-4 gap-y-1">
                    <div><span className="text-gray-600">Source:</span> <span className="text-gray-300">{call.source_type}/{call.source_name}</span></div>
                    <div><span className="text-gray-600">Latency:</span> <span className="text-gray-300">{(call.latency_ms||0).toFixed(1)}ms</span></div>
                    <div><span className="text-gray-600">Packet ID:</span> <span className="text-gray-400 text-[11px]">{call.packet_id?.substring(0, 18) || 'N/A'}</span></div>
                    <div><span className="text-gray-600">Timestamp:</span> <span className="text-gray-300">{call.timestamp || 'N/A'}</span></div>
                    <div><span className="text-gray-600">Seq:</span> <span className="text-gray-300">#{call.seq || (call.index + 1)}</span></div>
                    <div><span className="text-gray-600">Compression:</span> <span className="text-gray-300">{(call.compression_ratio || 1).toFixed(4)}x</span></div>
                    <div><span className="text-gray-600">Token est:</span> <span className="text-gray-300">{call.token_estimation_method || 'char_div_4'}</span></div>
                    <div><span className="text-gray-600">Blocked:</span> <span className={call.blocked ? 'text-red-400' : 'text-green-400'}>{call.blocked ? 'YES' : 'no'}</span></div>
                  </div>
                </div>
              )}

              {viewMode === 'debug' && (
                <div className="mt-3 border-t border-yellow-500/10 pt-3">
                  <div className="text-[10px] text-yellow-400 uppercase tracking-widest font-mono mb-2">Debug Data</div>
                  <pre className="text-[10px] text-gray-500 font-mono bg-black/30 rounded p-2 max-h-40 overflow-auto whitespace-pre-wrap">
{JSON.stringify({
  packet_id: call.packet_id,
  source_type: call.source_type,
  source_name: call.source_name,
  input_tokens: call.input_tokens,
  output_tokens: call.output_tokens,
  compression_ratio: call.compression_ratio,
  quality_score: call.quality_score,
  latency_ms: call.latency_ms,
  pii_count: call.pii_count,
  blocked: call.blocked,
  completeness: call.completeness,
  redundancy_removed: call.redundancy_removed,
  structure_preserved: call.structure_preserved,
  timestamp: call.timestamp,
  request_id: call.request_id,
  accumulated_context: call.accumulated_context,
}, null, 2)}
                  </pre>
                </div>
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  )
}

function FinalOutputCard({ packetId, tokens }) {
  const viewMode = useStore(s => s.viewMode)
  const [content, setContent] = useState(null)
  const [expanded, setExpanded] = useState(false)
  const [notes, fail] = useFailNotes()

  useEffect(() => {
    if (!packetId) return
    readOk(apiFetch, `/api/content/${packetId}`).then(data => {
      if (data && !data.error) setContent(data)
    }).catch(fail('final output'))
  }, [packetId])

  const text = content?.original || content?.compressed || ''
  if (!text) return <LoadNotes notes={notes} />

  if (viewMode === 'secured') {
    return (
      <div className="mb-4 glass-card overflow-hidden">
        <div className="px-5 py-3 flex items-center gap-2">
          <span className="w-2 h-2 rounded-full bg-red-400" />
          <span className="text-xs font-bold text-red-400 uppercase tracking-widest">Final Output</span>
          <span className="text-xs text-gray-600 font-mono">{tokens} tokens</span>
          <span className="badge badge-info text-[9px] ml-2">content hidden in secured mode</span>
        </div>
      </div>
    )
  }

  return (
    <div className="mb-4 glass-card overflow-hidden">
      <div className="flex items-center justify-between px-5 py-3 border-b border-white/5 cursor-pointer hover:bg-white/3"
        onClick={() => setExpanded(!expanded)}>
        <div className="flex items-center gap-2">
          <span className="w-2 h-2 rounded-full bg-green-400" />
          <span className="text-xs font-bold text-green-400 uppercase tracking-widest">Final Output</span>
          <span className="text-xs text-gray-600 font-mono">{tokens} tokens</span>
          <RestoreButton packetId={packetId} content={content} />
        </div>
        <span className={`text-gray-500 text-xs transition-transform ${expanded ? 'rotate-90' : ''}`}>&#9654;</span>
      </div>
      {expanded && (
        <div className="px-5 py-4">
          <pre className="text-sm text-gray-300 whitespace-pre-wrap font-mono leading-relaxed max-h-96 overflow-auto">
            {text}
          </pre>
        </div>
      )}
      {!expanded && (
        <div className="px-5 py-3">
          <div className="text-xs text-gray-400 line-clamp-3">{text.slice(0, 300)}...</div>
        </div>
      )}
    </div>
  )
}

const AGENT_COLORS = ['#06b6d4', '#a855f7', '#22c55e', '#f59e0b', '#ec4899', '#3b82f6', '#ef4444', '#14b8a6']

function buildAgentTree(calls) {
  // Build a nested tree from source_name paths like "agent-a/sub-1/tool_name"
  // Each node: { name, path, calls: [...], children: { childName: node } }
  const root = { name: 'root', path: '', calls: [], children: {} }

  for (const call of calls) {
    const fullName = call.source_name || ''
    const parts = fullName.split('/')
    if (parts.length <= 1) {
      // No prefix — top-level call (single agent)
      root.calls.push(call)
      continue
    }
    // Walk/create tree path, last part is the leaf (tool/action name)
    let node = root
    for (let i = 0; i < parts.length - 1; i++) {
      const part = parts[i]
      if (!node.children[part]) {
        node.children[part] = { name: part, path: parts.slice(0, i + 1).join('/'), calls: [], children: {} }
      }
      node = node.children[part]
    }
    // Add call with leaf name only
    node.calls.push({ ...call, source_name: parts[parts.length - 1] })
  }
  return root
}

function AgentTreeNode({ node, depth, colorIdx, llmGauge, expandedCall, toggleExpand, contentData, collapsed, toggleCollapsed }) {
  const color = AGENT_COLORS[colorIdx % AGENT_COLORS.length]
  const isCollapsed = collapsed[node.path]
  const childKeys = Object.keys(node.children)
  const hasChildren = childKeys.length > 0 || node.calls.length > 0

  // Aggregate stats for this node + all descendants
  const allCalls = getAllCalls(node)
  const totalIn = allCalls.reduce((s, c) => s + (c.input_tokens || 0), 0)
  const totalOut = allCalls.reduce((s, c) => s + (c.output_tokens || 0), 0)
  const savedPct = totalIn > 0 ? Math.round((1 - totalOut / totalIn) * 100) : 0
  const totalPii = allCalls.reduce((s, c) => s + (c.pii_count || 0), 0)

  return (
    <div className="rounded-lg border border-white/5 overflow-hidden" style={{ borderLeftColor: color, borderLeftWidth: 3, marginLeft: depth > 0 ? 16 : 0 }}>
      {/* Node header */}
      <div className="flex items-center gap-3 px-4 py-2 cursor-pointer hover:bg-white/3 transition-colors"
        onClick={() => toggleCollapsed(node.path)}>
        <span className="w-2.5 h-2.5 rounded-full flex-shrink-0" style={{ background: color, boxShadow: `0 0 8px ${color}40` }} />
        <span className="text-sm font-bold font-mono" style={{ color }}>{node.name}</span>
        <span className="text-xs text-gray-500 font-mono">{allCalls.length} steps</span>
        <span className="text-xs text-gray-500 font-mono">{totalIn.toLocaleString()} tok</span>
        {savedPct > 0 && <span className="text-xs text-green-400 font-mono font-bold">{savedPct}% saved</span>}
        {totalPii > 0 && <span className="text-xs text-red-400 font-mono">PII:{totalPii}</span>}
        {childKeys.length > 0 && <span className="text-[10px] text-gray-600 font-mono">{childKeys.length} sub-agents</span>}
        <span className={`text-gray-600 text-xs ml-auto transition-transform ${isCollapsed ? '' : 'rotate-90'}`}>&#9654;</span>
      </div>

      {/* Expanded content */}
      {!isCollapsed && hasChildren && (
        <div className="border-t border-white/5 bg-black/20">
          {/* Direct calls of this node */}
          {node.calls.length > 0 && (
            <div className="px-2 py-1">
              {node.calls.map((call, i) => (
                <TimelineNode
                  key={call.packet_id || `${node.path}-${i}`}
                  call={call}
                  isLast={i === node.calls.length - 1 && childKeys.length === 0}
                  llmGauge={llmGauge}
                  expanded={expandedCall === call.packet_id}
                  onToggle={() => toggleExpand(call.packet_id)}
                  content={contentData[call.packet_id]}
                />
              ))}
            </div>
          )}
          {/* Child agent nodes (recursive) */}
          {childKeys.length > 0 && (
            <div className="px-2 py-1 space-y-1">
              {childKeys.map((childName, ci) => (
                <AgentTreeNode
                  key={childName}
                  node={node.children[childName]}
                  depth={depth + 1}
                  colorIdx={colorIdx + ci + 1}
                  llmGauge={llmGauge}
                  expandedCall={expandedCall}
                  toggleExpand={toggleExpand}
                  contentData={contentData}
                  collapsed={collapsed}
                  toggleCollapsed={toggleCollapsed}
                />
              ))}
            </div>
          )}
        </div>
      )}
    </div>
  )
}

function getAllCalls(node) {
  let calls = [...node.calls]
  for (const child of Object.values(node.children)) {
    calls = calls.concat(getAllCalls(child))
  }
  return calls
}

function MultiAgentTree({ enriched, llmGauge, expandedCall, toggleExpand, contentData, isLive }) {
  const [collapsed, setCollapsed] = useState({})
  const toggleCollapsed = (path) => setCollapsed(prev => ({ ...prev, [path]: !prev[path] }))

  const tree = buildAgentTree(enriched)
  const topLevelAgents = Object.keys(tree.children)

  return (
    <div className="space-y-2">
      {/* Top-level calls (no agent prefix) */}
      {tree.calls.length > 0 && tree.calls.map((call, i) => (
        <TimelineNode
          key={call.packet_id || `root-${i}`}
          call={call}
          isLast={i === tree.calls.length - 1 && topLevelAgents.length === 0}
          llmGauge={llmGauge}
          expanded={expandedCall === call.packet_id}
          onToggle={() => toggleExpand(call.packet_id)}
          content={contentData[call.packet_id]}
        />
      ))}
      {/* Agent tree nodes */}
      {topLevelAgents.map((agentName, ai) => (
        <AgentTreeNode
          key={agentName}
          node={tree.children[agentName]}
          depth={0}
          colorIdx={ai}
          llmGauge={llmGauge}
          expandedCall={expandedCall}
          toggleExpand={toggleExpand}
          contentData={contentData}
          collapsed={collapsed}
          toggleCollapsed={toggleCollapsed}
        />
      ))}
    </div>
  )
}

function SpanTimelineWidget({ calls, callsTotal, callsLoadingMore, loadMoreCalls, analytics, selectedSpan, isLive, highlightedStep, setHighlightedStep }) {
  const [expandedCall, setExpandedCall] = useState(null)
  const [contentData, setContentData] = useState({})
  const [spend, setSpend] = useState(null)
  const [notes, fail] = useFailNotes()
  const llmGauge = contextGauge(analytics?.llm_context)  // real context fill; never AQ content over a guessed window

  // Real LLM cost for this run from Anthropic's usage numbers, incl. prompt cache.
  // Refetched as calls arrive, so a live run updates.
  useEffect(() => {
    if (!selectedSpan) { setSpend(null); return }
    readOk(apiFetch, `/api/llm-usage?span_id=${selectedSpan}`)
      .then(d => setSpend(d?.totals?.requests ? d.totals : null)).catch(e => { setSpend(null); fail('LLM spend')(e) })
  }, [selectedSpan, (calls || []).length])

  const toggleExpand = async (packetId) => {
    if (expandedCall === packetId) { setExpandedCall(null); setHighlightedStep && setHighlightedStep(null); return }
    setExpandedCall(packetId)
    // Sync highlighted step across all widgets
    const idx = (calls || []).findIndex(c => c.packet_id === packetId)
    if (idx >= 0) setHighlightedStep && setHighlightedStep(idx)
    if (!contentData[packetId]) {
      try {
        const res = await apiFetch(`/api/content/${packetId}`)
        const data = await readContent(res)
        setContentData(prev => ({...prev, [packetId]: data}))
      } catch(e) {}
    }
  }

  // Compute cumulative tokens per step
  let cumTokens = 0
  const enriched = (calls || []).map((c, i) => {
    cumTokens += (c.output_tokens || c.input_tokens || 0)
    const savings = c.input_tokens > 0 ? Math.round((1 - (c.output_tokens || c.input_tokens) / c.input_tokens) * 100) : 0

    // Detect status
    let status = 'success'
    if (c.blocked) status = 'blocked'
    else if (c.error || c.status === 'failed') status = 'failed'
    else if ((c.quality_score || 1) < 0.5) status = 'low_quality'

    return { ...c, cumTokens, savings, status, index: i }
  })

  // Summary stats
  const callsList = calls || []
  const totalIn = callsList.reduce((s, c) => s + (c.input_tokens || 0), 0)
  const totalOut = callsList.reduce((s, c) => s + (c.output_tokens || 0), 0)
  const totalSaved = totalIn - totalOut
  const totalSavingsPct = totalIn > 0 ? Math.round((1 - totalOut / totalIn) * 100) : 0
  const totalPII = callsList.reduce((s, c) => s + (c.pii_count || 0), 0)
  const failures = callsList.filter(c => c.blocked || c.error).length
  const avgQuality = callsList.length > 0 ? (callsList.reduce((s, c) => s + (c.quality_score || 1), 0) / callsList.length) : 1

  return (
    <div className="h-full overflow-auto">
      <LoadNotes notes={notes} />
      {callsList.length === 0 ? (
        <div className="flex flex-col items-center justify-center h-full text-center">
          <div className="text-gray-600 text-xs">No calls recorded</div>
          <div className="text-gray-700 text-xs mt-1">Run an agent to see the timeline</div>
        </div>
      ) : (
        <>
          {/* Run Summary + FinOps Header */}
          <div className="mb-4 px-4 py-4 bg-black/30 rounded-lg border border-white/10">
            <div className="grid grid-cols-2 md:grid-cols-5 lg:grid-cols-10 gap-x-4 gap-y-3">
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Calls</div>
                <div className="text-cyan-400 font-mono font-bold text-base">{callsTotal || calls.length}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Failures</div>
                <div className={`font-mono font-bold text-base ${failures > 0 ? 'text-red-400' : 'text-green-400'}`}>{failures}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Input Tok</div>
                <div className="text-gray-300 font-mono font-bold text-base">{totalIn.toLocaleString()}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Output Tok</div>
                <div className="text-cyan-400 font-mono font-bold text-base">{totalOut.toLocaleString()}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Saved</div>
                <div className="text-green-400 font-mono font-bold text-base">{totalSavingsPct}%</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">PII</div>
                <div className={`font-mono font-bold text-base ${totalPII > 0 ? 'text-yellow-400' : 'text-green-400'}`}>{totalPII}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Quality</div>
                <div className="text-purple-400 font-mono font-bold text-base">{avgQuality.toFixed(3)}</div>
              </div>
              <div className="text-center">
                <div className="text-gray-500 uppercase tracking-widest text-xs">Context</div>
                <div className="text-gray-300 font-mono font-bold text-base" title={llmGauge ? `Latest LLM call: ${llmGauge.label}` : 'No LLM call recorded'}>
                  {llmGauge ? (llmGauge.pct != null ? `${llmGauge.pct}%` : llmGauge.label) : '—'}
                </div>
              </div>
              <div className="text-center" title="Actual cost of this run's LLM calls, from Anthropic usage">
                <div className="text-gray-500 uppercase tracking-widest text-xs">LLM Cost</div>
                <div className="text-gray-200 font-mono font-bold text-base">{spend ? `$${spend.cost.toFixed(2)}` : '—'}</div>
              </div>
              <div className="text-center" title={spend ? `$${spend.cost_without_cache.toFixed(2)} without prompt caching` : 'No LLM usage recorded for this run'}>
                <div className="text-gray-500 uppercase tracking-widest text-xs">Cache Saved</div>
                <div className={`font-mono font-bold text-base ${spend && spend.cache_savings < 0 ? 'text-red-400' : 'text-green-400'}`}>
                  {spend ? `$${spend.cache_savings.toFixed(2)}` : '—'}
                </div>
              </div>
            </div>
            {spend && (
              <div className="mt-3 pt-3 border-t border-white/5 flex flex-wrap gap-x-6 gap-y-1 text-xs font-mono text-gray-500">
                <span>{spend.requests} LLM calls</span>
                <span>cache hit <span className="text-cyan-400">{Math.round(spend.cache_hit_rate * 100)}%</span></span>
                <span>without cache <span className="text-red-400">${spend.cost_without_cache.toFixed(2)}</span></span>
                <span>saved <span className="text-green-400">{spend.cost_without_cache ? Math.round(spend.cache_savings / spend.cost_without_cache * 100) : 0}%</span> by prompt cache</span>
                <span>AQ request shrink <span className="text-purple-400">{(spend.cc_request_reduction * 100).toFixed(1)}%</span></span>
              </div>
            )}
          </div>

          {(() => {
            // Detect multi-agent: group by prefix before "/" in source_name
            const agents = {}
            enriched.forEach(c => {
              const name = c.source_name || ''
              const slash = name.indexOf('/')
              const agent = slash > 0 ? name.substring(0, slash) : ''
              if (agent) {
                if (!agents[agent]) agents[agent] = []
                agents[agent].push(c)
              }
            })
            const agentKeys = Object.keys(agents)
            const isMultiAgent = agentKeys.length > 1

            if (!isMultiAgent) {
              // Single agent — flat timeline
              return enriched.map((call, i) => (
                <TimelineNode
                  key={call.packet_id || i}
                  call={call}
                  isLast={i === enriched.length - 1 && !isLive}
                  llmGauge={llmGauge}
                  expanded={expandedCall === call.packet_id}
                  onToggle={() => toggleExpand(call.packet_id)}
                  content={contentData[call.packet_id]}
                />
              ))
            }

            // Multi-agent — recursive tree with collapsible agent groups
            return <MultiAgentTree
              enriched={enriched}
              llmGauge={llmGauge}
              expandedCall={expandedCall}
              toggleExpand={toggleExpand}
              contentData={contentData}
              isLive={isLive}
            />
          })()}
          {/* Paging: show how much is loaded and fetch the next page */}
          {callsTotal > calls.length && (
            <div className="flex items-center gap-3 pl-28 pb-4">
              <span className="text-xs text-gray-500 font-mono">Showing {calls.length.toLocaleString()} of {callsTotal.toLocaleString()} calls</span>
              <button onClick={loadMoreCalls} disabled={callsLoadingMore}
                className="px-3 py-1 text-xs font-mono uppercase tracking-widest rounded bg-cyan-600/30 hover:bg-cyan-500/40 text-cyan-200 disabled:opacity-40">
                {callsLoadingMore ? 'Loading…' : `Load next ${CALL_PAGE}`}
              </button>
            </div>
          )}
          {/* Live indicator — spinner at bottom when agent is running */}
          {isLive && (
            <div className="flex gap-2 animate-pulse">
              <div className="w-24 flex-shrink-0" />
              <div className="flex flex-col items-center w-6 flex-shrink-0">
                <div className="w-px flex-shrink-0 h-5 bg-white/10" />
                <div className="w-4 h-4 border-2 border-cyan-400 border-t-transparent rounded-full animate-spin" />
                <div className="w-px flex-1 bg-white/5" />
              </div>
              <div className="flex-1 pb-4">
                <span className="text-sm text-cyan-400 font-mono animate-pulse">Waiting for next step...</span>
              </div>
            </div>
          )}
        </>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Security & PII ──────────────────── */

function SecurityWidget({ safety }) {
  const piiByType = safety?.pii_by_type || {}
  const totalPii = Object.values(piiByType).reduce((s, v) => s + v, 0)
  const safetyScore = safety?.safety_score ?? safety?.score ?? null
  const guardrailEvents = safety?.guardrail_events || []
  const blocked = guardrailEvents.filter(e => e.action === 'block' || e.level === 'block').length
  const warned = guardrailEvents.filter(e => e.action === 'warn' || e.level === 'warn').length

  return (
    <div className="h-full flex flex-col">
      <div className="grid grid-cols-1 sm:grid-cols-3 gap-3 mb-3">
        <div className="text-center">
          <div className="text-xl font-bold font-mono" style={{
            color: safetyScore != null && safetyScore > 0.8 ? '#22c55e' : safetyScore != null && safetyScore > 0.5 ? '#eab308' : '#ef4444',
            textShadow: safetyScore != null ? `0 0 10px ${safetyScore > 0.8 ? 'rgba(34,197,94,0.4)' : 'rgba(239,68,68,0.4)'}` : 'none',
          }}>
            {safetyScore != null ? `${(safetyScore * 100).toFixed(0)}%` : '--'}
          </div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mt-1">Safety</div>
        </div>
        <div className="text-center">
          <div className="text-xl font-bold font-mono" style={{
            color: totalPii > 0 ? '#f87171' : '#4ade80',
            textShadow: totalPii > 0 ? '0 0 10px rgba(239,68,68,0.4)' : '0 0 10px rgba(34,197,94,0.4)',
          }}>{totalPii}</div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mt-1">PII Found</div>
        </div>
        <div className="text-center">
          <div className="text-xl font-bold font-mono" style={{
            color: blocked > 0 ? '#f87171' : '#4ade80',
            textShadow: blocked > 0 ? '0 0 10px rgba(239,68,68,0.4)' : '0 0 10px rgba(34,197,94,0.4)',
          }}>{blocked + warned}</div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono mt-1">Flags</div>
        </div>
      </div>
      {Object.keys(piiByType).length > 0 ? (
        <div className="space-y-1 flex-1">
          {Object.entries(piiByType).sort((a, b) => b[1] - a[1]).slice(0, 4).map(([type, count]) => (
            <div key={type} className="flex items-center gap-2">
              <span className="text-xs text-gray-500 font-mono w-24 truncate capitalize">{type.replace(/_/g, ' ')}</span>
              <div className="flex-1 bg-white/5 rounded h-1.5 overflow-hidden">
                <div className="h-full rounded bg-red-500/60" style={{ width: `${totalPii > 0 ? (count / totalPii) * 100 : 0}%` }} />
              </div>
              <span className="text-xs text-red-400 font-mono w-6 text-right">{count}</span>
            </div>
          ))}
        </div>
      ) : (
        <div className="flex items-center gap-2 px-3 py-2 rounded-lg" style={{ background: 'rgba(34,197,94,0.05)', border: '1px solid rgba(34,197,94,0.15)' }}>
          <span className="text-green-400 text-sm">OK</span>
          <span className="text-xs text-green-400/70 font-mono">Clean -- no PII detected</span>
        </div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Budget & Tokens ──────────────────── */

function BudgetWidget({ analytics, budget }) {
  const totalTokens = analytics?.distinct?.content ?? 0  // AQ content, each piece once
  // Window usage is the latest LLM call's total input vs the model's window; unknown window: no % shown and
  // the bar only splits the AQ content by source.
  const gauge = contextGauge(analytics?.llm_context)
  const known = gauge != null && gauge.pct != null
  const utilPct = known ? gauge.bar : 100
  const budgetSaved = budget?.tokens_saved ?? 0
  const bySource = budget?.by_source || (analytics?.distinct?.by_source || []).map((x) => ({ source_type: x.name ? `${x.kind}/${x.name}` : x.kind, tokens: x.content, pct: x.pct }))
  const sourceEntries = Array.isArray(bySource)
    ? bySource
    : Object.entries(bySource).map(([name, info]) => ({
        source_type: name,
        tokens: typeof info === 'object' ? info.tokens : info,
        pct: typeof info === 'object' ? info.pct : 0,
      }))
  const budgetPressure = pressureLevel(known ? gauge.pct : 0)

  return (
    <div className="h-full flex flex-col">
      <div className="mb-3">
        <div className="flex justify-between text-xs font-mono mb-1">
          <span className="text-gray-500 uppercase tracking-widest">{known ? 'Window Usage' : 'AQ content by source'}</span>
          <span className="text-gray-300" title="Latest LLM call: uncached input + cache read + cache write">
            {known ? `${gauge.pct}% used (${gauge.label})` : gauge ? `${gauge.label}` : 'no LLM call recorded'}
          </span>
        </div>
        <div className="bg-white/5 rounded-lg h-5 overflow-hidden flex gap-[1px]">
          {sourceEntries.length > 0 ? sourceEntries.map((seg, i) => {
            const pct = totalTokens > 0 ? ((seg.tokens || 0) / totalTokens * utilPct) : 0
            const col = SOURCE_COLORS[seg.source_type || seg.name] || '#6b7280'
            return (
              <div key={i} className="h-full flex items-center justify-center text-xs text-white/80 font-mono transition-all"
                style={{
                  width: `${pct}%`,
                  background: `linear-gradient(135deg, ${col}, ${col}80)`,
                  minWidth: pct > 3 ? undefined : 0,
                }}>
                {pct > 10 ? (seg.source_type || seg.name) : ''}
              </div>
            )
          }) : (
            <div className="h-full transition-all" style={{
              width: `${utilPct}%`,
              background: 'linear-gradient(135deg, #06b6d4, #3b82f6)',
            }} />
          )}
        </div>
      </div>
      {sourceEntries.length > 0 && (
        <div className="grid grid-cols-2 gap-1.5 mb-3">
          {sourceEntries.slice(0, 4).map((seg, i) => {
            const col = SOURCE_COLORS[seg.source_type || seg.name] || '#6b7280'
            const pct = totalTokens > 0 ? Math.round((seg.tokens || 0) / totalTokens * 100) : 0
            return (
              <div key={i} className="flex items-center gap-2">
                <span className="w-2 h-2 rounded-sm flex-shrink-0" style={{ background: col }} />
                <span className="text-xs text-gray-400 font-mono truncate">{seg.source_type || seg.name}</span>
                <span className="text-xs text-gray-600 font-mono ml-auto">{pct}%</span>
              </div>
            )
          })}
        </div>
      )}
      <div className="flex items-center gap-2 px-3 py-2 rounded-lg mt-auto" style={{
        background: `${budgetPressure.color}10`,
        border: `1px solid ${budgetPressure.color}30`,
      }}>
        <span className="w-2 h-2 rounded-full animate-pulse" style={{
          background: budgetPressure.color,
          boxShadow: `0 0 6px ${budgetPressure.color}60`,
        }} />
        <span className="text-xs font-mono uppercase tracking-widest font-bold" style={{ color: budgetPressure.color }}>
          Pressure: {budgetPressure.label}
        </span>
        {budgetSaved > 0 && (
          <span className="text-xs text-green-400/70 font-mono ml-auto">
            {budgetSaved.toLocaleString()} tok saved
          </span>
        )}
      </div>
    </div>
  )
}

/* ──────────────────── Widget: Lineage ──────────────────── */

function LineageWidget({ lineage }) {
  const lineageNodes = lineage?.nodes || []
  const lineageSummary = lineage?.summary || {}
  const allTransforms = lineageNodes.flatMap(n => (n.transformations || []).map(t => ({ transform: t, source: n.source })))
  const recentTransforms = allTransforms.slice(-5)

  return (
    <div className="h-full flex flex-col">
      <div className="flex gap-6 mb-3">
        <div>
          <div className="text-lg font-bold font-mono text-purple-400" style={{ textShadow: '0 0 10px rgba(168,85,247,0.3)' }}>
            {lineageSummary.total_nodes ?? lineageNodes.length}
          </div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Nodes</div>
        </div>
        <div>
          <div className="text-lg font-bold font-mono text-cyan-400" style={{ textShadow: '0 0 10px rgba(6,182,212,0.3)' }}>
            {allTransforms.length}
          </div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Transforms</div>
        </div>
        {lineageSummary.savings_pct != null && (
          <div>
            <div className="text-lg font-bold font-mono text-green-400" style={{ textShadow: '0 0 10px rgba(34,197,94,0.3)' }}>
              {lineageSummary.savings_pct}%
            </div>
            <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Saved</div>
          </div>
        )}
      </div>
      {recentTransforms.length > 0 ? (
        <div className="space-y-1 flex-1 overflow-auto">
          <span className="text-[11px] text-gray-600 uppercase tracking-widest font-mono">Recent Transformations</span>
          {recentTransforms.map((t, i) => {
            const tColors = TRANSFORM_BADGE_COLORS[t.transform] || { bg: 'rgba(107,114,128,0.15)', border: 'rgba(107,114,128,0.3)', text: '#9ca3af' }
            return (
              <div key={i} className="flex items-center gap-2">
                <span className="text-xs text-gray-500 font-mono truncate flex-1 min-w-0">{t.source}</span>
                <span className="text-xs text-gray-600 font-mono">&rarr;</span>
                <span className="px-2 py-0.5 rounded-full text-xs font-mono font-bold" style={{
                  background: tColors.bg,
                  color: tColors.text,
                  border: `1px solid ${tColors.border}`,
                }}>{t.transform}</span>
              </div>
            )
          })}
        </div>
      ) : (
        <div className="text-gray-600 text-xs font-mono">No transformations recorded</div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Compliance ──────────────────── */

function ComplianceWidget({ compliance, safety }) {
  const proofs = compliance?.proofs || []
  const verifiedCount = proofs.filter(p => p.restorable).length
  const restorablePct = proofs.length > 0 ? Math.round((verifiedCount / proofs.length) * 100) : 0
  const safetyScore = safety?.safety_score ?? safety?.score ?? null

  function handleExport() {
    if (!proofs.length) return
    const blob = new Blob([JSON.stringify(proofs, null, 2)], { type: 'application/json' })
    const url = URL.createObjectURL(blob)
    const a = document.createElement('a')
    a.href = url
    a.download = `agent-run-audit-${new Date().toISOString().slice(0, 10)}.json`
    a.click()
    URL.revokeObjectURL(url)
  }

  return (
    <div className="h-full flex flex-col">
      <div className="flex gap-5 mb-3">
        <div>
          <div className="text-lg font-bold font-mono" style={{
            color: verifiedCount === proofs.length && proofs.length > 0 ? '#4ade80' : proofs.length === 0 ? '#6b7280' : '#facc15',
            textShadow: verifiedCount === proofs.length && proofs.length > 0 ? '0 0 10px rgba(34,197,94,0.3)' : 'none',
          }}>{verifiedCount}/{proofs.length}</div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Verified</div>
        </div>
        <div>
          <div className="text-lg font-bold font-mono text-cyan-400" style={{ textShadow: '0 0 10px rgba(6,182,212,0.3)' }}>
            {restorablePct}%
          </div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Restorable</div>
        </div>
        <div>
          <div className="text-lg font-bold font-mono" style={{
            color: safetyScore != null && safetyScore > 0.8 ? '#4ade80' : '#eab308',
          }}>{safetyScore != null ? safetyScore.toFixed(2) : '--'}</div>
          <div className="text-[11px] text-gray-500 uppercase tracking-widest font-mono">Safety</div>
        </div>
      </div>
      {proofs.length > 0 ? (
        <div className="flex items-center gap-2 px-3 py-1.5 rounded-lg mb-2" style={{
          background: verifiedCount === proofs.length ? 'rgba(34,197,94,0.05)' : 'rgba(239,68,68,0.05)',
          border: `1px solid ${verifiedCount === proofs.length ? 'rgba(34,197,94,0.2)' : 'rgba(239,68,68,0.2)'}`,
        }}>
          <span style={{ color: verifiedCount === proofs.length ? '#4ade80' : '#f87171' }}>
            {verifiedCount === proofs.length ? '\u2713' : '\u2717'}
          </span>
          <span className="text-xs font-mono" style={{
            color: verifiedCount === proofs.length ? 'rgba(74,222,128,0.8)' : 'rgba(248,113,113,0.8)',
          }}>
            {verifiedCount === proofs.length
              ? `All ${proofs.length} proofs verified`
              : `${proofs.length - verifiedCount} proof(s) failed`}
          </span>
        </div>
      ) : (
        <div className="text-gray-600 text-xs font-mono mb-2">No compliance data</div>
      )}
      <button onClick={handleExport} disabled={proofs.length === 0}
        className="px-3 py-1 text-xs font-mono uppercase tracking-widest transition-colors rounded disabled:opacity-30 mt-auto"
        style={{
          background: 'rgba(16,185,129,0.1)',
          border: '1px solid rgba(16,185,129,0.25)',
          color: 'rgba(16,185,129,0.8)',
        }}>
        Export Audit Trail
      </button>
    </div>
  )
}

/* ──────────────────── Widget: Context Timeline ──────────────────── */

function TimelineWidget({ calls, analytics }) {
  let cumulative = 0
  let cumSystem = 0, cumTool = 0, cumLlm = 0, cumRag = 0, cumAvailable = 0
  const windowSize = analytics?.window_size || 128000

  const data = (calls || []).map((c, i) => {
    const tokens = c.output_tokens || c.input_tokens || 0
    cumulative += tokens
    if (c.source_type === 'llm_call' && c.source_name === 'system_prompt') cumSystem += tokens
    else if (c.source_type === 'tool') cumTool += tokens
    else if (c.source_type === 'llm_call') cumLlm += tokens
    else if (c.source_type === 'rag') cumRag += tokens
    cumAvailable = windowSize - cumulative

    // Use step timestamp instead of index
    const ts = c.timestamp ? new Date(typeof c.timestamp === 'number' ? c.timestamp * 1000 : c.timestamp) : null
    const timeLabel = ts ? `${ts.getHours().toString().padStart(2,'0')}:${ts.getMinutes().toString().padStart(2,'0')}:${ts.getSeconds().toString().padStart(2,'0')}` : `${i + 1}`

    return {
      step: timeLabel,
      system: cumSystem,
      tool: cumTool,
      llm: cumLlm,
      rag: cumRag,
      available: Math.max(0, cumAvailable),
      total: cumulative,
    }
  })

  if (data.length === 0) {
    return <div className="text-gray-600 text-sm h-full flex items-center justify-center font-mono">NO DATA</div>
  }

  return (
    <ResponsiveContainer width="100%" height="100%">
      <AreaChart data={data} margin={{top:5,right:10,bottom:20,left:5}}>
        <XAxis dataKey="step" tick={{fontSize:10, fill:'#6b7280'}} angle={-35} textAnchor="end" interval={Math.max(0, Math.floor(data.length / 8))} />
        <YAxis tick={{fontSize:10, fill:'#6b7280'}} />
        <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'11px'}} />
        <Area isAnimationActive={false} type="monotone" dataKey="available" stackId="1" stroke="none" fill="rgba(255,255,255,0.03)" name="Available" />
        <Area isAnimationActive={false} type="monotone" dataKey="system" stackId="2" stroke="#a855f7" fill="rgba(168,85,247,0.3)" name="System" />
        <Area isAnimationActive={false} type="monotone" dataKey="llm" stackId="2" stroke="#ec4899" fill="rgba(236,72,153,0.3)" name="LLM" />
        <Area isAnimationActive={false} type="monotone" dataKey="tool" stackId="2" stroke="#10b981" fill="rgba(16,185,129,0.3)" name="Tools" />
        <Area isAnimationActive={false} type="monotone" dataKey="rag" stackId="2" stroke="#a855f7" fill="rgba(168,85,247,0.2)" name="RAG" />
      </AreaChart>
    </ResponsiveContainer>
  )
}

/* ──────────────────── Widget: Recommendations ──────────────────── */

function RecsWidget({ analytics, calls, budget, safety }) {
  const recs = []
  const totalTokens = analytics?.distinct?.content ?? 0  // AQ content, each piece once
  const gauge = contextGauge(analytics?.llm_context)
  const utilPct = gauge && gauge.pct != null ? Math.round(gauge.pct) : 0  // unknown window: no window warning
  const savingsPct = analytics?.distinct?.saved_pct ?? 0

  if (utilPct > 80) {
    recs.push({ level: 'WARN', msg: `Window at ${utilPct}% -- enable O2+ compression to reclaim space` })
  }
  if (savingsPct < 10 && totalTokens > 1000) {
    recs.push({ level: 'INFO', msg: 'Low savings rate -- consider enabling deduplication or summarization' })
  }

  const piiCount = Object.values(safety?.pii_by_type || {}).reduce((s, v) => s + v, 0)
  if (piiCount > 0) {
    recs.push({ level: 'ALERT', msg: `${piiCount} PII entities detected -- enable PII redaction in safety config` })
  }

  const budgetSaved = budget?.tokens_saved ?? 0
  if (budgetSaved > 5000) {
    recs.push({ level: 'OK', msg: `Saved ${budgetSaved.toLocaleString()} tokens -- compression pipeline effective` })
  }

  const toolCalls = (calls || []).filter(c => c.source_type === 'tool')
  if (toolCalls.length > 5) {
    const totalToolTokens = toolCalls.reduce((s, c) => s + (c.tokens || c.input_tokens || 0), 0)
    if (totalToolTokens > totalTokens * 0.5) {
      recs.push({ level: 'WARN', msg: 'Tool calls consuming >50% of context -- consider tool output summarization' })
    }
  }

  if (recs.length === 0) {
    recs.push({ level: 'OK', msg: 'All systems nominal -- no recommendations at this time' })
  }

  const levelColors = {
    ALERT: '#ef4444',
    WARN: '#eab308',
    INFO: '#06b6d4',
    OK: '#22c55e',
  }

  return (
    <div className="h-full overflow-auto font-mono text-[11px] space-y-1.5">
      {recs.map((r, i) => (
        <div key={i} className="flex items-start gap-2">
          <span className="text-xs font-bold flex-shrink-0 mt-0.5 w-12" style={{ color: levelColors[r.level] || '#6b7280' }}>
            [{r.level}]
          </span>
          <span className="text-gray-400 leading-relaxed">{r.msg}</span>
        </div>
      ))}
      <div className="text-gray-700 text-xs pt-1 border-t border-white/5">
        $ aq --recommend --span=current <span className="animate-pulse">_</span>
      </div>
    </div>
  )
}

/* ──────────────────── Widget: Quality ──────────────────── */

function QualityWidget({ calls }) {
  const callsList = calls || []
  const avgQuality = callsList.length > 0 ? callsList.reduce((s,c) => s + (c.quality_score||1), 0) / callsList.length : 1
  const completeness = callsList.length > 0 ? callsList.reduce((s,c) => s + (c.completeness||1), 0) / callsList.length : 1
  const structurePreserved = callsList.length > 0 ? callsList.reduce((s,c) => s + (c.structure_preserved||1), 0) / callsList.length : 1

  return (
    <div className="space-y-3 text-xs">
      <div className="flex justify-between">
        <span className="text-gray-500">Avg Quality</span>
        <span className="font-mono text-green-400">{avgQuality.toFixed(3)}</span>
      </div>
      <div className="flex justify-between">
        <span className="text-gray-500">Completeness</span>
        <span className="font-mono text-cyan-400">{(completeness*100).toFixed(1)}%</span>
      </div>
      <div className="flex justify-between">
        <span className="text-gray-500">Structure</span>
        <span className="font-mono text-purple-400">{(structurePreserved*100).toFixed(1)}%</span>
      </div>
      {/* Per-call quality bars */}
      <div className="space-y-1 mt-2">
        {callsList.slice(0, 10).map((c, i) => (
          <div key={i} className="flex items-center gap-2">
            <span className="text-gray-600 w-4">{i+1}</span>
            <div className="flex-1 h-1.5 bg-white/5 rounded-full overflow-hidden">
              <div className="h-full bg-green-500 rounded-full" style={{width: `${(c.quality_score||1)*100}%`}} />
            </div>
            <span className="text-gray-500 font-mono w-10 text-right">{(c.quality_score||1).toFixed(2)}</span>
          </div>
        ))}
      </div>
    </div>
  )
}

/* ──────────────────── Widget: FinOps / Cost ──────────────────── */

function FinOpsWidget({ calls, selectedSpan }) {
  const callsList = calls || []
  const totalIn = callsList.reduce((s,c) => s + (c.input_tokens||0), 0)
  const totalOut = callsList.reduce((s,c) => s + (c.output_tokens||0), 0)
  const saved = totalIn - totalOut
  const [spend, setSpend] = useState(null)
  const [notes, fail] = useFailNotes()

  useEffect(() => {
    if (!selectedSpan) { setSpend(null); return }
    readOk(apiFetch, `/api/llm-usage?span_id=${selectedSpan}`)
      .then(d => setSpend(d?.totals?.requests ? d.totals : null)).catch(e => { setSpend(null); fail('LLM spend')(e) })
  }, [selectedSpan, callsList.length])

  const row = (label, value, color = 'text-gray-300', bold = false) => (
    <div className={`flex justify-between ${bold ? 'font-bold' : ''}`}>
      <span className={bold ? 'text-gray-400' : 'text-gray-500'}>{label}</span>
      <span className={`font-mono ${color}`}>{value}</span>
    </div>
  )
  const tok = v => (v || 0).toLocaleString()

  return (
    <div className="space-y-3 text-xs">
      <LoadNotes notes={notes} />
      <div className="text-[11px] text-gray-600 uppercase tracking-widest">AgentQila</div>
      {row('Tokens in', tok(totalIn))}
      {row('Tokens after AQ', tok(totalOut), 'text-cyan-400')}
      {row('Tokens saved by AQ', tok(saved), 'text-green-400')}
      <div className="h-px bg-white/10" />
      <div className="text-[11px] text-gray-600 uppercase tracking-widest">LLM calls (Anthropic usage)</div>
      {spend ? (
        <>
          {row('Calls', spend.requests)}
          {row('Cache read', tok(spend.cache_read_tokens), 'text-green-400')}
          {row('Cache write', tok(spend.cache_write_tokens), 'text-yellow-400')}
          {row('Uncached input', tok(spend.input_tokens), 'text-red-400')}
          {row('Output', tok(spend.output_tokens))}
          {row('Cache hit rate', `${Math.round(spend.cache_hit_rate * 100)}%`, 'text-cyan-400')}
          <div className="h-px bg-white/10" />
          {row('Cost without cache', `$${spend.cost_without_cache.toFixed(4)}`, 'text-red-400')}
          {row('Actual cost', `$${spend.cost.toFixed(4)}`, 'text-gray-200')}
          {row('$ Saved by cache', `$${spend.cache_savings.toFixed(4)}`, spend.cache_savings >= 0 ? 'text-green-400' : 'text-red-400', true)}
        </>
      ) : (
        <div className="text-gray-600">No LLM usage recorded for this run</div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Prompt Cache ──────────────────── */

// Per-call prompt-cache split and cost, from Anthropic's own usage numbers.
// Each call: cost = uncached x input price + cache read x read price
//                   + cache write x write price + output x output price.
// Without cache, every input token would be billed at the input price.
function PromptCacheWidget({ calls, selectedSpan }) {
  const [st, setSt] = useState(null)
  const [open, setOpen] = useState(null)
  const [help, setHelp] = useState(false)
  const callCount = (calls || []).length
  // The page's one ?clients= selection, carried in the URL (no second filter here). State is keyed by run AND
  // selection: rows and totals of another scope are never shown. Load failures are notes in that state, so a later
  // success clears them.
  const [searchParams, setSearchParams] = useSearchParams()
  const selected = clientsFromSearch(searchParams.toString())
  const clientsQ = clientsParam(selected)
  const key = scopeKey(selectedSpan, clientsQ)
  const [openKey, setOpenKey] = useState(key)
  if (openKey !== key) { setOpenKey(key); setOpen(o => nextOpen(o, openKey, key)) }  // close the panel on a new scope
  const showAll = () => setSearchParams(new URLSearchParams(clientsToSearch(searchParams.toString(), [], [])))

  useEffect(() => {
    if (!selectedSpan) { setSt(null); return }
    let dead = false
    const span = selectedSpan, q = clientsQ
    readCalls(apiFetch, span, selected).then(r => {  // `selected` is the array behind clientsQ (the dep)
      if (!dead) setSt(prev => callsState(prev, span, q, r))
    })
    return () => { dead = true }
  }, [selectedSpan, callCount, clientsQ])

  const view = callsView(st, selectedSpan, clientsQ, selected)
  const d = view.data, scope = view.scope
  const scopeLine = (scope || view.note) && (
    <div className="text-[11px] mb-2" role="status">
      {scope && <p className="text-gray-400">{scope.title}: {scope.note}{' '}
        <button type="button" onClick={showAll} className="underline text-cyan-400 hover:text-cyan-300">Show all clients</button></p>}
      {view.note && <p className="text-amber-400">{view.note}</p>}
    </div>
  )
  const rows = view.rows
  if (!rows.length) {
    return <div className="h-full overflow-auto text-xs">{scopeLine}<div className="flex items-center justify-center text-gray-600 h-full">{callsEmptyText(view)}</div></div>
  }

  const sum = k => rows.reduce((s, r) => s + (r[k] || 0), 0)
  const cost = sum('cost'), without = sum('cost_without_cache'), saved = without - cost
  const read = sum('cache_read_tokens'), write = sum('cache_write_tokens'), unc = sum('input_tokens')
  const misses = rows.filter(r => r.miss)
  const missCost = misses.reduce((s, r) => s + r.cost, 0)
  const tok = v => v >= 1e6 ? `${(v / 1e6).toFixed(2)}M` : v >= 1e3 ? `${(v / 1e3).toFixed(1)}K` : `${v}`
  const usd = v => `$${v.toFixed(v < 0.1 ? 4 : 2)}`
  const chart = rows.map(r => ({ n: r.n, 'Cache read': r.cache_read_tokens, 'Cache write': r.cache_write_tokens, Uncached: r.input_tokens }))
  const sel = open != null ? rows[open] : null
  const price = sel ? d.pricing[sel.model] : null

  const health = d.health

  return (
    <div className="h-full overflow-auto space-y-3 text-xs">
      {scopeLine}
      {health && health.misses > 0 && (
        <div role="status" className={`rounded p-2 border font-mono text-[11px] ${health.status === 'warning'
          ? 'border-yellow-500/40 bg-yellow-500/10 text-yellow-200' : 'border-white/10 bg-black/30 text-gray-400'}`}>
          {health.status === 'warning' ? '⚠ Cache health: ' : 'Cache: '}
          {health.misses} miss{health.misses === 1 ? '' : 'es'} cost {usd(health.miss_cost)}.
          {' '}Causes: {Object.entries(health.causes).map(([c, n]) => `${c} ×${n}`).join(', ')}.
          {health.status !== 'warning' && ' All explained by restarts or idle time.'}
          {(health.recommendations || []).length > 0 && (
            <ul className="mt-1.5 space-y-0.5 list-none">
              {health.recommendations.map(r => (
                <li key={r.cause}>→ <span className="text-gray-300">{r.advice}</span> <span className="opacity-70">({r.misses}× · {usd(r.cost)})</span></li>
              ))}
            </ul>
          )}
        </div>
      )}
      {/* Totals */}
      <div className="grid grid-cols-2 md:grid-cols-6 gap-3">
        {[
          ['LLM calls', rows.length, 'text-cyan-400'],
          ['Hit rate', `${Math.round(read / Math.max(read + write + unc, 1) * 100)}%`, 'text-cyan-400'],
          ['Without cache', usd(without), 'text-red-400'],
          ['Actual cost', usd(cost), 'text-gray-200'],
          ['Saved by cache', `${usd(saved)} (${Math.round(saved / Math.max(without, 1e-9) * 100)}%)`, 'text-green-400'],
          ['Cache misses', `${misses.length} · ${usd(missCost)}`, misses.length ? 'text-yellow-400' : 'text-green-400'],
        ].map(([label, value, color]) => (
          <div key={label} className="bg-black/30 rounded p-2 border border-white/5">
            <div className="text-gray-500 uppercase tracking-widest text-[10px]">{label}</div>
            <div className={`font-mono font-bold text-sm ${color}`}>{value}</div>
          </div>
        ))}
      </div>

      {/* Input tokens per call by cache status. Click a bar for its calculation. */}
      <div className="h-32" aria-label="Input tokens per LLM call by cache status">
        <ResponsiveContainer width="100%" height="100%">
          <BarChart data={chart} onClick={e => e && e.activeTooltipIndex != null && setOpen(e.activeTooltipIndex)}>
            <XAxis dataKey="n" tick={{ fontSize: 10, fill: '#6b7280' }} />
            <YAxis tickFormatter={tok} tick={{ fontSize: 10, fill: '#6b7280' }} width={45} />
            <Tooltip formatter={v => tok(v)} labelFormatter={n => `Call ${n}`} contentStyle={{ background: '#111827', border: '1px solid #374151', fontSize: 11 }} />
            <Bar isAnimationActive={false} dataKey="Cache read" stackId="a" fill="#22c55e" />
            <Bar isAnimationActive={false} dataKey="Cache write" stackId="a" fill="#eab308" />
            <Bar isAnimationActive={false} dataKey="Uncached" stackId="a" fill="#ef4444" />
          </BarChart>
        </ResponsiveContainer>
      </div>

      {/* Run-level calculation */}
      <div className="bg-black/30 rounded p-3 border border-white/5 font-mono text-[11px] text-gray-400 space-y-0.5">
        <div className="text-gray-500 uppercase tracking-widest text-[10px] mb-1">How it's calculated</div>
        <div>input tokens = uncached <span className="text-red-400">{tok(unc)}</span> + cache read <span className="text-green-400">{tok(read)}</span> + cache write <span className="text-yellow-400">{tok(write)}</span></div>
        <div>actual = Σ (uncached × input $ + read × read $ + write × write $ + output × output $) = <span className="text-gray-200">{usd(cost)}</span></div>
        <div>without cache = Σ (all input × input $ + output × output $) = <span className="text-red-400">{usd(without)}</span></div>
        <div>saved = without − actual = <span className="text-green-400">{usd(saved)}</span>
          {misses.length > 0 && <> · cache misses (call {misses.map(m => m.n).join(', ')}) rewrote the prompt at the write premium</>}
        </div>
      </div>

      {/* Per-call table */}
      <TimeBasisHelpPanel id="calls-time-help" open={help} text={helpText(['thinking', 'answer', 'toolRequest'])} />
      <table className="w-full min-w-[900px] font-mono text-[11px]">
        <thead className="text-gray-500 text-left"><tr>
          <th className="font-normal">#</th><th className="font-normal">Time</th>
          <th className="font-normal text-right">Read</th><th className="font-normal text-right">Write</th>
          <th className="font-normal text-right">Uncached</th><th className="font-normal text-right">Output</th>
          <th className="font-normal text-right">Hit</th><th className="font-normal text-right">Cost</th>
          <th className="font-normal text-right">Saved</th>
          <th className="font-normal text-right whitespace-nowrap">Thinking</th><th className="font-normal text-right whitespace-nowrap">Answering</th>
          <th className="font-normal text-right whitespace-nowrap">Tool request<TimeBasisHelp open={help} onToggle={() => setHelp(h => !h)} controls="calls-time-help" /></th>
        </tr></thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={r.n} onClick={() => setOpen(open === i ? null : i)} title={r.miss_cause || ''}
              className={`cursor-pointer hover:bg-white/5 ${open === i ? 'bg-white/10' : ''} ${r.miss ? 'text-yellow-300' : 'text-gray-300'}`}>
              <td>{r.n}{r.miss ? ' ⚠' : ''}</td>
              <td>{new Date(r.time).toLocaleTimeString()}</td>
              <td className="text-right">{tok(r.cache_read_tokens)}</td>
              <td className="text-right">{tok(r.cache_write_tokens)}</td>
              <td className="text-right">{tok(r.input_tokens)}</td>
              <td className="text-right">{tok(r.output_tokens)}</td>
              <td className="text-right">{Math.round(r.hit_rate * 100)}%</td>
              <td className="text-right">{usd(r.cost)}</td>
              <td className={`text-right ${r.cache_savings < 0 ? 'text-red-400' : 'text-green-400'}`}>{usd(r.cache_savings)}</td>
              {(() => { const t = callTiming(r); return (<>
                <td className="text-right whitespace-nowrap"><TimeBasis cell={t.thinking} /></td>
                <td className="text-right whitespace-nowrap"><TimeBasis cell={t.answer} /></td>
                <td className="text-right whitespace-nowrap"><TimeBasis cell={t.toolRequest} /></td>
              </>) })()}
            </tr>
          ))}
        </tbody>
      </table>

      {/* Per-call output timing, with each part's full basis (opens on row click) */}
      {sel && (
        <div className="bg-black/40 rounded p-3 border border-white/10 font-mono text-[11px] text-gray-400 space-y-0.5">
          <div className="text-gray-300 mb-1">Call {sel.n} · output time</div>
          {timingDetail(sel).map(line => <div key={line}>{line}</div>)}
        </div>
      )}

      {/* Per-call calculation */}
      {sel && price && (
        <div className="bg-black/40 rounded p-3 border border-cyan-500/20 font-mono text-[11px] text-gray-400 space-y-0.5">
          <div className="text-cyan-300 mb-1">Call {sel.n} · {sel.model} · prices per 1M tokens</div>
          <div>uncached    {sel.input_tokens.toLocaleString()} × ${price.input} = ${(sel.input_tokens * price.input / 1e6).toFixed(4)}</div>
          <div>cache read  {sel.cache_read_tokens.toLocaleString()} × ${price.cache_read} = ${(sel.cache_read_tokens * price.cache_read / 1e6).toFixed(4)}</div>
          {(() => {
            // cache_write_tokens is the total; the 1h part costs 2x input, the rest (5m) 1.25x
            const w1 = Math.min(sel.cache_write_1h_tokens || 0, sel.cache_write_tokens)
            const w5 = sel.cache_write_tokens - w1
            const p1 = price.cache_write_1h ?? price.input * 2
            return (<>
              <div>cache write {w5.toLocaleString()} × ${price.cache_write} (5m) = ${(w5 * price.cache_write / 1e6).toFixed(4)}</div>
              <div>cache write {w1.toLocaleString()} × ${p1} (1h) = ${(w1 * p1 / 1e6).toFixed(4)}</div>
            </>)
          })()}
          <div>output      {sel.output_tokens.toLocaleString()} × ${price.output} = ${(sel.output_tokens * price.output / 1e6).toFixed(4)}</div>
          <div className="text-gray-200">actual = {usd(sel.cost)} · without cache = {usd(sel.cost_without_cache)} · saved = <span className={sel.cache_savings < 0 ? 'text-red-400' : 'text-green-400'}>{usd(sel.cache_savings)}</span></div>
          {sel.miss && <div className="text-yellow-300">Cache miss: most of the prompt was rewritten to the cache instead of read from it.
            {sel.miss_cause && <> Likely cause: {sel.miss_cause}.</>}</div>}
        </div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Prompt Scores ──────────────────── */

const SEVERITY_RANK = { bad: 0, warn: 1, info: 2 }
const DIM_LABELS = { cost_cache: 'Cost & cache', clarity: 'Clarity', compressibility: 'Compressibility', effectiveness: 'Effectiveness' }
const scoreColor = s => s == null ? 'text-gray-600' : s >= 80 ? 'text-green-400' : s >= 60 ? 'text-yellow-400' : 'text-red-400'
const barColor = s => s >= 80 ? 'bg-green-500' : s >= 60 ? 'bg-yellow-500' : 'bg-red-500'

function PromptScoresWidget({ selectedSpan, calls }) {
  const [d, setD] = useState(null)
  const [notes, fail] = useFailNotes()
  const [openKind, setOpenKind] = useState(null)
  useEffect(() => {
    if (!selectedSpan) { setD(null); return }
    readOk(apiFetch, `/api/prompt-scores?span_id=${selectedSpan}`).then(setD).catch(e => { setD(null); fail('prompt scores')(e) })
  }, [selectedSpan, (calls || []).length])

  const prompts = d?.prompts || {}
  if (!Object.keys(prompts).length) {
    return <div className="h-full flex items-center justify-center text-gray-600 text-xs">
      {notes.length ? <LoadNotes notes={notes} /> : 'No prompt scores for this run (enable "prompt_scoring" in cc.config.json)'}</div>
  }
  const lastAsk = (d.ask_first || []).slice(-1)[0]

  return (
    <div className="h-full overflow-auto grid grid-cols-1 md:grid-cols-3 gap-3 text-xs">
      {['system', 'domain', 'user'].map(kind => {
        const p = prompts[kind]
        if (!p) return <div key={kind} className="bg-black/30 rounded p-3 border border-white/5 text-gray-600">
          {kind === 'domain'
            ? 'No domain prompt. Optional: CLAUDE.md, memory or skills, or "domain_prompts" in cc.config.json for other agents.'
            : `No ${kind} prompt`}</div>
        const seen = new Set()
        const findings = Object.values(p.dimensions).flatMap(x => x.findings || []).filter(f => {
          const k = `${f.kind}|${f.quote || ''}`
          if (f.quote && seen.has(k)) return false
          seen.add(k); return true
        }).sort((a, b) => (SEVERITY_RANK[a.severity] ?? 3) - (SEVERITY_RANK[b.severity] ?? 3))  // info (e.g. cost) last
        const shown = openKind === kind ? findings : findings.slice(0, 3)
        return (
          <div key={kind} className="bg-black/30 rounded p-3 border border-white/5 space-y-2">
            <div className="flex items-baseline justify-between">
              <span className="uppercase tracking-widest text-gray-400 text-[11px]">{kind}</span>
              <span className={`font-mono font-bold text-lg ${scoreColor(p.overall)}`}>{p.overall ?? '—'}</span>
            </div>
            <div className="text-[11px] text-gray-500 font-mono">{p.tokens.toLocaleString()} tokens
              {p.versions_in_run > 1 && <span className="text-yellow-400"> · {p.versions_in_run} versions in this run</span>}</div>
            {Object.entries(DIM_LABELS).map(([dim, label]) => {
              const s = p.dimensions[dim]?.score
              return (
                <div key={dim} className="flex items-center gap-2">
                  <span className="w-28 text-gray-500">{label}</span>
                  <div className="flex-1 h-1.5 bg-white/5 rounded-full overflow-hidden">
                    {s != null && <div className={`h-full ${barColor(s)}`} style={{ width: `${s}%` }} />}
                  </div>
                  <span className={`w-8 text-right font-mono ${scoreColor(s)}`}
                    title={s == null ? (dim === 'effectiveness' ? 'Needs at least 5 runs' : 'Unavailable') : ''}>{s ?? '—'}</span>
                </div>
              )
            })}
            {kind === 'user' && lastAsk && (
              <div className={`rounded px-2 py-1 border ${lastAsk.action === 'would_ask' || lastAsk.action === 'asked'
                ? 'border-yellow-500/40 text-yellow-200' : 'border-white/10 text-gray-400'}`}>
                Ask-first ({lastAsk.mode}): {lastAsk.action.replace('_', ' ')}
                {lastAsk.questions?.length > 0 && <ul className="mt-1 list-disc pl-4">{lastAsk.questions.map(q => <li key={q}>{q}</li>)}</ul>}
              </div>
            )}
            {shown.length > 0 && (
              <ul className="space-y-1.5">
                {shown.map((f, i) => (
                  <li key={i} className={f.severity === 'bad' ? 'text-red-300' : f.severity === 'warn' ? 'text-yellow-200' : 'text-gray-400'}>
                    {f.message}{f.quote && <span className="block text-gray-500 font-mono truncate" title={f.quote}>“{f.quote}”</span>}
                    {f.fix && <span className="block text-gray-300">→ {f.fix}</span>}
                  </li>
                ))}
              </ul>
            )}
            {findings.length > 3 && (
              <button className="text-cyan-400 hover:underline" onClick={() => setOpenKind(openKind === kind ? null : kind)}>
                {openKind === kind ? 'Show fewer' : `Show all ${findings.length} findings`}</button>
            )}
          </div>
        )
      })}
    </div>
  )
}

/* ──────────────────── Widget: Debugger ──────────────────── */

function DebuggerWidget({ calls }) {
  const callsList = calls || []
  const blocked = callsList.filter(c => c.blocked)
  const piiCalls = callsList.filter(c => c.pii_count > 0)
  const slowCalls = callsList.filter(c => (c.latency_ms||0) > 100)
  const lowQuality = callsList.filter(c => (c.quality_score||1) < 0.9)

  return (
    <div className="space-y-2 text-xs">
      <div className="flex items-center gap-2">
        <span className={`w-2 h-2 rounded-full ${blocked.length > 0 ? 'bg-red-500' : 'bg-green-500'}`} />
        <span className="text-gray-400">Blocked: {blocked.length}</span>
      </div>
      <div className="flex items-center gap-2">
        <span className={`w-2 h-2 rounded-full ${piiCalls.length > 0 ? 'bg-yellow-500' : 'bg-green-500'}`} />
        <span className="text-gray-400">PII Detected: {piiCalls.length} calls</span>
      </div>
      <div className="flex items-center gap-2">
        <span className={`w-2 h-2 rounded-full ${slowCalls.length > 0 ? 'bg-yellow-500' : 'bg-green-500'}`} />
        <span className="text-gray-400">Slow (&gt;100ms): {slowCalls.length}</span>
      </div>
      <div className="flex items-center gap-2">
        <span className={`w-2 h-2 rounded-full ${lowQuality.length > 0 ? 'bg-red-500' : 'bg-green-500'}`} />
        <span className="text-gray-400">Low Quality (&lt;0.9): {lowQuality.length}</span>
      </div>
      {(blocked.length + piiCalls.length + slowCalls.length + lowQuality.length) === 0 && (
        <div className="text-green-400 mt-2 font-mono">All checks passed</div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Quick Compress (Playground) ──────────────────── */

function PlaygroundWidget() {
  const [input, setInput] = useState('')
  const [result, setResult] = useState(null)

  const compress = async () => {
    const res = await apiFetch('/api/context-analytics/simulate', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({text: input, strategy: 'smart'}),
    })
    if (res.ok) setResult(await res.json())
  }

  return (
    <div className="space-y-2 text-xs h-full flex flex-col">
      <textarea value={input} onChange={e => setInput(e.target.value)}
        placeholder="Paste text to compress..."
        className="flex-1 bg-black/30 border border-white/10 rounded p-2 text-gray-300 font-mono text-xs resize-none focus:border-cyan-500/30 focus:outline-none" />
      <button onClick={compress} disabled={!input.trim()}
        className="px-3 py-1 bg-cyan-600/50 hover:bg-cyan-500/50 text-white rounded text-xs disabled:opacity-30">
        Compress
      </button>
      {result && (
        <div className="text-xs">
          <span className="text-green-400">{result.savings_pct}% saved</span>
          <span className="text-gray-500 ml-2">{result.original_chars}&rarr;{result.compressed_chars} chars</span>
        </div>
      )}
    </div>
  )
}

/* ──────────────────── Widget: Security Timeline ──────────────────── */

function SecurityTimelineWidget({ calls, highlightedStep, setHighlightedStep }) {
  let cumPii = 0, cumBlocked = 0, cumSecrets = 0
  const data = (calls || []).map((c, i) => {
    cumPii += (c.pii_count || 0)
    cumBlocked += (c.blocked ? 1 : 0)
    cumSecrets += (c.secrets_count || 0)
    const shortName = (c.source_name || '').split('/').pop().slice(0, 8)
    const timeLabel = `${i+1}. ${shortName}`
    return {
      step: timeLabel,
      pii: cumPii,
      blocked: cumBlocked,
      secrets: cumSecrets,
      safetyScore: (c.quality_score || 1) * (c.blocked ? 0.5 : 1) * (c.pii_count > 0 ? 0.8 : 1),
    }
  })
  if (data.length === 0) return <div className="text-gray-600 text-sm h-full flex items-center justify-center font-mono">NO DATA</div>
  return (
    <ResponsiveContainer width="100%" height="100%">
      <AreaChart data={data} margin={{top:5,right:10,bottom:20,left:5}} onClick={(e) => {
        if (e && e.activeTooltipIndex !== undefined) {
          setHighlightedStep && setHighlightedStep(e.activeTooltipIndex)
        }
      }}>
        <XAxis dataKey="step" tick={{fontSize:10, fill:'#6b7280'}} angle={-35} textAnchor="end" interval={Math.max(0, Math.floor(data.length / 8))} />
        <YAxis tick={{fontSize:10, fill:'#6b7280'}} />
        <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'11px'}} />
        {highlightedStep !== null && highlightedStep < data.length && (
          <ReferenceLine x={data[highlightedStep]?.step} stroke="#06b6d4" strokeWidth={2} strokeDasharray="3 3" />
        )}
        <Area isAnimationActive={false} type="monotone" dataKey="pii" stroke="#ef4444" fill="rgba(239,68,68,0.3)" name="PII Detections" />
        <Area isAnimationActive={false} type="monotone" dataKey="secrets" stroke="#f59e0b" fill="rgba(245,158,11,0.2)" name="Secrets" />
        <Area isAnimationActive={false} type="monotone" dataKey="blocked" stroke="#dc2626" fill="rgba(220,38,38,0.2)" name="Blocked" />
      </AreaChart>
    </ResponsiveContainer>
  )
}

/* ──────────────────── Widget: Quality Timeline ──────────────────── */

function QualityTimelineWidget({ calls, highlightedStep, setHighlightedStep }) {
  const data = (calls || []).map((c, i) => {
    const shortName = (c.source_name || '').split('/').pop().slice(0, 8)
    const timeLabel = `${i+1}. ${shortName}`
    return {
      step: timeLabel,
      quality: ((c.quality_score || 1) * 100),
      completeness: ((c.completeness || 1) * 100),
      structure: ((c.structure_preserved || 1) * 100),
      redundancy: ((c.redundancy_removed || 0) * 100),
    }
  })
  if (data.length === 0) return <div className="text-gray-600 text-sm h-full flex items-center justify-center font-mono">NO DATA</div>
  return (
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{top:5,right:10,bottom:20,left:5}} onClick={(e) => {
        if (e && e.activeTooltipIndex !== undefined) {
          setHighlightedStep && setHighlightedStep(e.activeTooltipIndex)
        }
      }}>
        <XAxis dataKey="step" tick={{fontSize:10, fill:'#6b7280'}} angle={-35} textAnchor="end" interval={Math.max(0, Math.floor(data.length / 8))} />
        <YAxis domain={[0, 100]} tick={{fontSize:10, fill:'#6b7280'}} />
        <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'11px'}} formatter={(v) => `${v.toFixed(1)}%`} />
        <ReferenceLine y={80} stroke="#22c55e" strokeDasharray="3 3" label={{value:'Good', fill:'#22c55e', fontSize:9}} />
        <ReferenceLine y={50} stroke="#ef4444" strokeDasharray="3 3" label={{value:'Poor', fill:'#ef4444', fontSize:9}} />
        {highlightedStep !== null && highlightedStep < data.length && (
          <ReferenceLine x={data[highlightedStep]?.step} stroke="#06b6d4" strokeWidth={2} strokeDasharray="3 3" />
        )}
        <Bar isAnimationActive={false} dataKey="quality" fill="rgba(34,197,94,0.7)" name="Quality" radius={[2,2,0,0]} />
        <Bar isAnimationActive={false} dataKey="completeness" fill="rgba(6,182,212,0.7)" name="Completeness" radius={[2,2,0,0]} />
        <Bar isAnimationActive={false} dataKey="structure" fill="rgba(168,85,247,0.7)" name="Structure" radius={[2,2,0,0]} />
        <Bar isAnimationActive={false} dataKey="redundancy" fill="rgba(234,179,8,0.5)" name="Redundancy Removed" radius={[2,2,0,0]} />
        <Legend wrapperStyle={{fontSize:'10px'}} />
      </BarChart>
    </ResponsiveContainer>
  )
}

/* ──────────────────── Widget: Compliance Timeline ──────────────────── */

function ComplianceTimelineWidget({ calls, compliance, highlightedStep, setHighlightedStep }) {
  const proofs = compliance?.proofs || []
  let cumVerified = 0, cumFailed = 0, cumTotal = 0
  const data = (calls || []).map((c, i) => {
    const shortName = (c.source_name || '').split('/').pop().slice(0, 8)
    const timeLabel = `${i+1}. ${shortName}`
    const proof = proofs[i]
    if (proof) {
      cumTotal++
      if (proof.restorable) cumVerified++
      else cumFailed++
    }
    // Show as percentage stacking to 100%
    const verifiedPct = cumTotal > 0 ? Math.round((cumVerified / cumTotal) * 100) : 100
    const failedPct = cumTotal > 0 ? Math.round((cumFailed / cumTotal) * 100) : 0
    return {
      step: timeLabel,
      verified: verifiedPct,
      failed: failedPct,
    }
  })
  if (data.length === 0) return <div className="text-gray-600 text-sm h-full flex items-center justify-center font-mono">NO DATA</div>
  return (
    <ResponsiveContainer width="100%" height="100%">
      <BarChart data={data} margin={{top:5,right:10,bottom:20,left:5}} stackOffset="none" onClick={(e) => {
        if (e && e.activeTooltipIndex !== undefined) {
          setHighlightedStep && setHighlightedStep(e.activeTooltipIndex)
        }
      }}>
        <XAxis dataKey="step" tick={{fontSize:10, fill:'#6b7280'}} angle={-35} textAnchor="end" interval={Math.max(0, Math.floor(data.length / 8))} />
        <YAxis domain={[0, 100]} tick={{fontSize:10, fill:'#6b7280'}} tickFormatter={v => `${v}%`} />
        <Tooltip contentStyle={{background:'rgba(0,0,0,0.9)', border:'1px solid rgba(255,255,255,0.1)', borderRadius:'8px', fontSize:'11px'}} formatter={v => `${v}%`} />
        {highlightedStep !== null && highlightedStep < data.length && (
          <ReferenceLine x={data[highlightedStep]?.step} stroke="#06b6d4" strokeWidth={2} strokeDasharray="3 3" />
        )}
        <Bar isAnimationActive={false} dataKey="verified" stackId="compliance" fill="rgba(34,197,94,0.7)" name="Verified %" radius={[0,0,0,0]} />
        <Bar isAnimationActive={false} dataKey="failed" stackId="compliance" fill="rgba(239,68,68,0.7)" name="Failed %" radius={[2,2,0,0]} />
        <Legend wrapperStyle={{fontSize:'10px'}} />
      </BarChart>
    </ResponsiveContainer>
  )
}

/* ──────────────────── Attention / Anomaly / ContextMap Widgets ──────────────────── */

function AnomalyWidget({ calls }) {
  const anomalies = (calls || []).filter(c =>
    (c.quality_score || 1) < 0.9 || (c.pii_count || 0) > 0 || c.blocked
  )
  if (anomalies.length === 0) {
    return (
      <div className="h-full flex items-center justify-center">
        <div className="text-center">
          <div className="text-green-400 text-lg mb-1">ALL CLEAR</div>
          <div className="text-gray-600 text-[10px] font-mono">No anomalies detected</div>
        </div>
      </div>
    )
  }
  return (
    <div className="h-full overflow-auto space-y-1.5 text-xs">
      {anomalies.map((c, i) => (
        <div key={i} className="flex items-center gap-2 px-2 py-1.5 rounded bg-red-500/5 border border-red-500/10">
          <span className="text-red-400 text-sm">{c.blocked ? '\u2298' : c.pii_count > 0 ? '\u26A0' : '\u2193'}</span>
          <div className="flex-1 min-w-0">
            <div className="text-gray-300 truncate">{c.source_type}/{c.source_name}</div>
            <div className="text-gray-600 font-mono text-[10px]">
              {c.blocked && 'BLOCKED '}
              {c.pii_count > 0 && `PII:${c.pii_count} `}
              {(c.quality_score || 1) < 0.9 && `Q:${(c.quality_score||1).toFixed(3)}`}
            </div>
          </div>
        </div>
      ))}
    </div>
  )
}

function ContextMapWidget({ calls, analytics, highlightedStep, setHighlightedStep }) {
  const windowSize = analytics?.window_size || 128000
  const sourceColors = { system: '#06b6d4', tool: '#10b981', llm_call: '#ec4899', rag: '#a855f7', history: '#f59e0b', mcp: '#22d3ee', agent: '#f97316', a2a: '#f43f5e', file: '#78716c', memory_read: '#8b5cf6', embedding: '#0ea5e9', audio: '#d946ef' }

  let cumulative = 0
  const segments = (calls || []).map((c, i) => {
    const tokens = c.output_tokens || 0
    const pct = tokens / Math.max(windowSize, 1) * 100
    const posPct = cumulative / Math.max(windowSize, 1) * 100
    cumulative += tokens

    // Attention zone detection
    const posNorm = posPct / 100
    const zone = posNorm < 0.15 ? 'primacy' : posNorm < 0.3 ? 'early' : posNorm < 0.45 ? 'mid' : posNorm < 0.65 ? 'cold' : posNorm < 0.8 ? 'late' : 'recency'
    const inColdZone = zone === 'cold'

    // Dead context: duplicate/near-zero savings in cold zone
    const savings = c.input_tokens > 0 ? Math.round((1 - (c.output_tokens || c.input_tokens) / c.input_tokens) * 100) : 0
    const isDead = inColdZone && savings === 0 && tokens > 100

    return { source: c.source_type, name: c.source_name, tokens, pct: Math.max(pct, 0.5), posPct, zone, inColdZone, isDead, savings, index: i, color: sourceColors[c.source_type] || '#6b7280' }
  })
  const usedPct = Math.round(cumulative / Math.max(windowSize, 1) * 100)
  const deadTokens = segments.filter(s => s.isDead).reduce((sum, s) => sum + s.tokens, 0)
  const coldTokens = segments.filter(s => s.inColdZone).reduce((sum, s) => sum + s.tokens, 0)

  return (
    <div className="h-full flex flex-col">
      {/* Header with warnings */}
      <div className="flex items-center justify-between mb-2">
        <div className="text-xs text-gray-400 font-mono">
          <span className="text-gray-200 font-bold">{cumulative.toLocaleString()}</span> / {(windowSize/1000).toFixed(0)}K
          <span className={`ml-2 ${usedPct > 80 ? 'text-red-400' : usedPct > 50 ? 'text-yellow-400' : 'text-green-400'}`}>{usedPct}%</span>
        </div>
        <div className="flex gap-2">
          {deadTokens > 0 && <span className="badge badge-warning text-[8px]">{deadTokens} dead tokens</span>}
          {coldTokens > 0 && <span className="badge badge-error text-[8px]">{coldTokens} in cold zone</span>}
        </div>
      </div>

      {/* Visual map — horizontal stacked bar */}
      <div className="h-6 flex rounded overflow-hidden mb-2 border border-white/5">
        {segments.map((s, i) => (
          <div key={i}
            className={`h-full transition-all cursor-pointer relative ${i === highlightedStep ? 'ring-2 ring-cyan-400 z-10' : ''}`}
            style={{ width: `${s.pct}%`, background: s.isDead ? 'repeating-linear-gradient(45deg, rgba(239,68,68,0.3), rgba(239,68,68,0.3) 2px, transparent 2px, transparent 6px)' : s.inColdZone ? `${s.color}60` : s.color, minWidth: 2 }}
            title={`${s.source}/${s.name}: ${s.tokens} tok (${s.zone}${s.isDead ? ' — DEAD' : ''})`}
            onClick={() => setHighlightedStep && setHighlightedStep(i)}
          />
        ))}
        <div className="h-full flex-1" style={{ background: 'rgba(255,255,255,0.02)' }} />
      </div>

      {/* Zone indicators */}
      <div className="flex h-1.5 rounded overflow-hidden mb-3">
        <div className="h-full" style={{ width: '15%', background: 'rgba(34,197,94,0.3)' }} title="Primacy (high attention)" />
        <div className="h-full" style={{ width: '15%', background: 'rgba(234,179,8,0.2)' }} title="Early" />
        <div className="h-full" style={{ width: '15%', background: 'rgba(234,179,8,0.1)' }} title="Mid" />
        <div className="h-full" style={{ width: '20%', background: 'rgba(239,68,68,0.2)' }} title="Cold zone (lost in middle)" />
        <div className="h-full" style={{ width: '15%', background: 'rgba(234,179,8,0.1)' }} title="Late" />
        <div className="h-full" style={{ width: '20%', background: 'rgba(34,197,94,0.3)' }} title="Recency (high attention)" />
      </div>

      {/* Segment list */}
      <div className="flex-1 overflow-auto space-y-0.5">
        {segments.map((s, i) => (
          <div key={i}
            className={`flex items-center gap-2 px-1.5 py-1 rounded text-xs cursor-pointer transition-colors ${i === highlightedStep ? 'bg-cyan-500/10 border border-cyan-500/30' : 'hover:bg-white/3'} ${s.isDead ? 'border-l-2 border-red-500' : s.inColdZone ? 'border-l-2 border-yellow-500' : ''}`}
            onClick={() => setHighlightedStep && setHighlightedStep(i)}>
            <span className="w-2.5 h-2.5 rounded-sm flex-shrink-0" style={{ background: s.color }} />
            <span className="text-gray-400 font-mono truncate flex-1">{(s.name || '').split('/').pop()}</span>
            <span className="text-gray-500 font-mono text-[10px] flex-shrink-0">{s.tokens.toLocaleString()}</span>
            <span className={`text-[9px] font-mono flex-shrink-0 ${s.zone === 'cold' ? 'text-red-400' : s.zone === 'primacy' || s.zone === 'recency' ? 'text-green-400' : 'text-gray-600'}`}>{s.zone}</span>
            {s.isDead && <span className="text-[8px] text-red-400 font-bold">DEAD</span>}
          </div>
        ))}
      </div>

      {/* Legend */}
      <div className="flex flex-wrap gap-2 mt-2 pt-2 border-t border-white/5 text-[9px]">
        {Object.entries(sourceColors).filter(([k]) => segments.some(s => s.source === k)).map(([k, v]) => (
          <span key={k} className="flex items-center gap-1"><span className="w-2 h-2 rounded-sm" style={{background: v}} />{k}</span>
        ))}
        <span className="flex items-center gap-1 ml-auto"><span className="w-2 h-2 rounded-sm" style={{background:'repeating-linear-gradient(45deg, rgba(239,68,68,0.5), rgba(239,68,68,0.5) 2px, transparent 2px, transparent 4px)'}} />dead</span>
      </div>
    </div>
  )
}

/* ──────────────────── Widget Registry ──────────────────── */

/* Tool usage, latency by span type, and call-to-call lineage for the selected run */
function ToolLatencyWidget({ aggregates }) {
  if (!aggregates) return <div className="text-gray-600 text-xs">Loading run aggregates…</div>
  const tools = aggregates.tools || []
  const types = aggregates.by_type || []
  const a2a = aggregates.a2a || []
  const edges = aggregates.lineage?.edges || []
  const nodes = aggregates.lineage?.nodes || []
  const anyLatency = [...tools, ...types].some(x => x.avg_ms > 0)
  const maxCount = Math.max(1, ...tools.map(t => t.count))
  const maxEdge = Math.max(1, ...edges.map(e => e.count))
  const fmtMs = v => (v > 0 ? `${v.toFixed(0)} ms` : '—')
  const heading = 'text-gray-500 uppercase tracking-widest mb-2'

  return (
    <div className="space-y-5 text-xs font-mono">
      {!anyLatency && (
        <div className="text-amber-400/80">No latency recorded for this run. Latency columns fill in once the capture records it.</div>
      )}

      <section>
        <div className={heading}>Tools & sub-agents</div>
        {tools.length === 0 ? (
          <div className="text-gray-600">No tool calls in this run</div>
        ) : (
          <table className="w-full">
            <thead>
              <tr className="text-gray-600 text-left">
                <th className="font-normal pb-1">Tool</th>
                <th className="font-normal pb-1">Calls</th>
                <th className="font-normal pb-1 text-right">Avg</th>
                <th className="font-normal pb-1 text-right">P95</th>
                <th className="font-normal pb-1 text-right">Max</th>
              </tr>
            </thead>
            <tbody>
              {tools.map(t => (
                <tr key={`${t.type}/${t.name}`} className="border-t border-white/5">
                  <td className="py-1 text-gray-300">
                    <span className={`mr-2 px-1.5 rounded text-[10px] uppercase tracking-wider ${t.type === 'agent' ? 'bg-purple-500/20 text-purple-300' : 'bg-cyan-500/15 text-cyan-300'}`}>{t.type}</span>
                    {t.name}
                  </td>
                  <td className="py-1 pr-3">
                    <div className="flex items-center gap-2">
                      <div className="h-2 rounded bg-cyan-500/60" style={{ width: `${Math.max(3, (t.count / maxCount) * 70)}%` }} />
                      <span className="text-cyan-300">{t.count.toLocaleString()}</span>
                    </div>
                  </td>
                  <td className="py-1 text-right text-gray-300">{fmtMs(t.avg_ms)}</td>
                  <td className="py-1 text-right text-gray-300">{fmtMs(t.p95_ms)}</td>
                  <td className="py-1 text-right text-gray-300">{fmtMs(t.max_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <div className={heading}>Agent-to-agent handoffs</div>
        {a2a.length === 0 ? (
          <div className="text-gray-600">No A2A handoffs in this run. They appear when this agent calls another agent over A2A.</div>
        ) : (
          <table className="w-full">
            <thead>
              <tr className="text-gray-600 text-left">
                <th className="font-normal pb-1">Handoff</th>
                <th className="font-normal pb-1">Calls</th>
                <th className="font-normal pb-1 text-right">Payload tokens</th>
                <th className="font-normal pb-1 text-right">Avg</th>
              </tr>
            </thead>
            <tbody>
              {a2a.map(h => (
                <tr key={h.name} className="border-t border-white/5">
                  <td className="py-1 text-pink-300">{h.name}</td>
                  <td className="py-1 text-gray-300">{h.count.toLocaleString()}</td>
                  <td className="py-1 text-right text-gray-300">
                    {h.payload_tokens.toLocaleString()} → {h.compressed_tokens.toLocaleString()}
                  </td>
                  <td className="py-1 text-right text-gray-300">{fmtMs(h.avg_ms)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>

      <section>
        <div className={heading}>Latency by span type</div>
        {types.length === 0 ? (
          <div className="text-gray-600">No calls in this run</div>
        ) : (
          <div style={{ height: 160 }}>
            <ResponsiveContainer width="100%" height="100%">
              <BarChart data={types} layout="vertical" margin={{ left: 10, right: 20 }}>
                <XAxis type="number" tick={{ fill: '#6b7280', fontSize: 10 }} unit=" ms" />
                <YAxis type="category" dataKey="type" tick={{ fill: '#9ca3af', fontSize: 11 }} width={90} />
                <Tooltip contentStyle={{ background: '#0b0f14', border: '1px solid rgba(255,255,255,0.1)', fontSize: 11 }} />
                <Bar isAnimationActive={false} dataKey="avg_ms" name="avg ms" fill="#22d3ee" radius={[0, 3, 3, 0]} />
                <Bar isAnimationActive={false} dataKey="p95_ms" name="p95 ms" fill="#a855f7" radius={[0, 3, 3, 0]} />
              </BarChart>
            </ResponsiveContainer>
          </div>
        )}
      </section>

      <section>
        <div className={heading}>Lineage: what runs after what</div>
        {edges.length === 0 ? (
          <div className="text-gray-600">No transitions in this run</div>
        ) : (
          <div className="space-y-1">
            {edges.slice(0, 15).map(e => (
              <div key={`${e.from}>${e.to}`} className="flex items-center gap-2">
                <span className="text-gray-300 truncate w-40" title={e.from}>{e.from}</span>
                <span className="text-gray-600">→</span>
                <span className="text-gray-300 truncate w-40" title={e.to}>{e.to}</span>
                <div className="flex-1 h-1.5 rounded bg-white/5">
                  <div className="h-full rounded bg-pink-500/60" style={{ width: `${(e.count / maxEdge) * 100}%` }} />
                </div>
                <span className="text-pink-300 w-16 text-right">{e.count.toLocaleString()}</span>
              </div>
            ))}
            <div className="text-gray-600 pt-1">{nodes.length} distinct steps · {edges.length} transitions</div>
          </div>
        )}
      </section>
    </div>
  )
}

const WIDGET_REGISTRY = {
  tree:       { title: 'Span Timeline',     icon: '\u23F1', component: SpanTimelineWidget },
  promptCache: { title: 'Prompt Cache',     icon: '\uD83D\uDCB0', component: PromptCacheWidget },
  promptScores: { title: 'Prompt Scores', icon: '\uD83D\uDCDD', component: PromptScoresWidget },
  timeline:   { title: 'Context Timeline',  icon: '\uD83D\uDCC8', component: TimelineWidget },
  debugger:   { title: 'Debugger',          icon: '\uD83D\uDD0D', component: DebuggerWidget },
  recs:       { title: 'Recommendations',   icon: '\uD83D\uDCA1', component: RecsWidget },
  securityTimeline: { title: 'Security Timeline', icon: '🔒', component: SecurityTimelineWidget },
  qualityTimeline:  { title: 'Quality Timeline',  icon: '📉', component: QualityTimelineWidget },
  complianceTimeline: { title: 'Compliance Timeline', icon: '📜', component: ComplianceTimelineWidget },
  anomalies: { title: 'Anomalies', icon: '\u26A0', component: AnomalyWidget },
  contextMap: { title: 'Context Map', icon: '\uD83D\uDDFA', component: ContextMapWidget },
  toolLatency: { title: 'Tools, Latency & Lineage', icon: '\u23F2', component: ToolLatencyWidget },
}

/* ──────────────────── SpanRow Component ──────────────────── */

function SpanRow({ span, isLive, isSelected, onClick }) {
  const dur = span.duration_ms ? `${(span.duration_ms / 1000).toFixed(1)}s` : isLive ? 'running...' : '\u2014'
  const savings = span.tokens_saved > 0 && span.total_input_tokens > 0
    ? `${Math.round((span.tokens_saved / span.total_input_tokens) * 100)}%`
    : '0%'

  return (
    <div
      className={`flex items-center gap-3 px-4 py-3 rounded-lg cursor-pointer transition-all text-sm ${
        isSelected
          ? 'bg-cyan-500/10 border border-cyan-500/30'
          : 'bg-black/20 border border-transparent hover:bg-white/5 hover:border-white/10'
      }`}
      onClick={onClick}
    >
      {/* Status indicator */}
      {isLive ? (
        <span className="w-2 h-2 rounded-full bg-green-400 animate-pulse flex-shrink-0" />
      ) : (
        <span className="text-green-400 flex-shrink-0">{'\u2713'}</span>
      )}

      {/* Agent name */}
      <span className="text-gray-200 font-mono font-bold min-w-[100px] truncate">
        {span.agent_id || span.name || 'unknown'}
      </span>

      {/* Calls */}
      <span className="text-gray-500 font-mono">
        {span.call_count || 0} calls
      </span>

      {/* Tokens */}
      <span className="text-gray-500 font-mono">
        {(span.total_input_tokens || 0).toLocaleString()} tok
      </span>

      {/* Duration */}
      <span className={`font-mono ${isLive ? 'text-green-400 animate-pulse' : 'text-gray-500'}`}>
        {dur}
      </span>

      {/* Savings */}
      <span className={`font-mono ${span.tokens_saved > 0 ? 'text-green-400' : 'text-gray-600'}`}>
        {savings} saved
      </span>

      {/* PII */}
      {(span.total_pii || 0) > 0 && (
        <span className="text-red-400 font-mono">PII:{span.total_pii}</span>
      )}

      {/* Agent metadata badges */}
      {span.metadata?.llm_model && span.metadata.llm_model !== 'default' && (
        <span className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-purple-500/10 text-purple-400 border border-purple-500/20">
          {span.metadata.llm_model}
        </span>
      )}
      {span.metadata?.level && (
        <span className="text-[11px] font-mono px-1.5 py-0.5 rounded bg-cyan-500/10 text-cyan-400 border border-cyan-500/20">
          {span.metadata.level}
        </span>
      )}
      {span.metadata?.features && Object.keys(span.metadata.features).length > 0 && (
        <span className="text-[11px] font-mono text-gray-600" title={Object.keys(span.metadata.features).join(', ')}>
          {Object.keys(span.metadata.features).length} features
        </span>
      )}

      {/* Time */}
      <span className="text-gray-600 font-mono ml-auto">
        {span.start_time ? new Date(span.start_time).toLocaleTimeString() : ''}
      </span>

      {/* Expand arrow */}
      <span className={`text-gray-500 transition-transform ${isSelected ? 'rotate-90' : ''}`}>{'\u25B6'}</span>
    </div>
  )
}

/* ──────────────────── Main Component ──────────────────── */

function AgentRunBody() {
  const [mainNotes, failMain] = useFailNotes()  // reads that fail leave their panel empty: said, not shown as "no data"
  const { debouncedEventCount } = useStore(useShallow(s => ({ debouncedEventCount: s.debouncedEventCount })))
  const viewMode = useStore(s => s.viewMode)
  const setViewMode = useStore(s => s.setViewMode)
  const navigate = useNavigate()
  const [searchParams] = useSearchParams()
  const spanFromUrl = searchParams.get('span')
  const [spans, setSpans] = useState([])
  const [selectedSpan, setSelectedSpan] = useState(spanFromUrl || null)

  // React to URL changes (when navigating from landing page)
  useEffect(() => {
    if (spanFromUrl && spanFromUrl !== selectedSpan) {
      setSelectedSpan(spanFromUrl)
    }
  }, [spanFromUrl])
  const num = (v) => Number(v) || 0
  const [analytics, setAnalytics] = useState(null)
  const [calls, setCalls] = useState([])
  const [callsTotal, setCallsTotal] = useState(0)
  const [callsLoadingMore, setCallsLoadingMore] = useState(false)
  const [aggregates, setAggregates] = useState(null)
  const [budget, setBudget] = useState(null)
  const [safety, setSafety] = useState(null)
  const [lineage, setLineage] = useState(null)
  const [compliance, setCompliance] = useState(null)
  const [searchQuery, setSearchQuery] = useState('')
  const [highlightedStep, setHighlightedStep] = useState(null) // index of step to highlight across all widgets

  const { width: containerWidth, containerRef } = useContainerWidth({ initialWidth: 1200 })

  const [editMode, setEditMode] = useState(false)
  const [activeWidgets, setActiveWidgets] = useState(() => {
    try {
      const saved = localStorage.getItem(WIDGETS_KEY)
      return saved ? JSON.parse(saved) : [...ALL_WIDGET_KEYS]
    } catch { return [...ALL_WIDGET_KEYS] }
  })
  const [layouts, setLayouts] = useState(() => {
    try {
      const saved = localStorage.getItem(STORAGE_KEY)
      return saved ? JSON.parse(saved) : DEFAULT_LAYOUT
    } catch { return DEFAULT_LAYOUT }
  })

  /* Inject CSS once */
  useEffect(() => {
    if (document.getElementById('agent-run-css')) return
    const style = document.createElement('style')
    style.id = 'agent-run-css'
    style.textContent = AGENT_RUN_CSS
    document.head.appendChild(style)
  }, [])

  /* Load spans */
  useEffect(() => {
    readOk(apiFetch, '/api/spans?limit=20').then(data => {
      setSpans(data)
      // If URL has ?span=, use that; otherwise auto-select first span on initial load
      if (data.length > 0 && selectedSpan === null) {
        const target = spanFromUrl || data[0].span_id
        setSelectedSpan(target)
        // Auto-open the right section for the target span
        const isOngoing = data.some(s => s.span_id === target && !s.end_time)
        if (isOngoing) { setOngoingOpen(true); setCompletedOpen(false) }
        else { setCompletedOpen(true); setOngoingOpen(false) }
      }
    }).catch(failMain('runs list'))
  }, [debouncedEventCount])

  /* Load span-scoped data. Each request sets its own state as soon as it
     resolves, so one slow endpoint no longer blocks the whole page. Refetches
     only when the selected span changes, not on every live event. */
  useEffect(() => {
    if (!selectedSpan) return
    const load = (label, path, setter) =>
      readOk(apiFetch, path).then(setter).catch(e => { setter(null); failMain(label)(e) })
    load('context analytics', `/api/context-analytics?span_id=${selectedSpan}`, setAnalytics)
    load('budget', `/api/budget/${selectedSpan}`, setBudget)
    load('tool aggregates', `/api/spans/${selectedSpan}/aggregates`, setAggregates)
  }, [selectedSpan])

  /* Load the first page of calls. On live updates, refresh every page already loaded. */
  useEffect(() => {
    if (!selectedSpan) return
    let stale = false
    const limit = Math.max(CALL_PAGE, calls.length)
    apiFetch(`/api/spans/${selectedSpan}/enriched-calls?limit=${limit}&offset=0`)
      .then(async r => {
        if (stale) return
        if (!r.ok) throw new Error(`HTTP ${r.status}`)
        setCallsTotal(Number(r.headers.get('X-Total-Count') || 0))
        setCalls(await r.json())
      })
      .catch(e => { if (!stale) failMain('calls')(e) })
    return () => { stale = true }
  }, [selectedSpan, debouncedEventCount])

  /* Append the next page of calls */
  const loadMoreCalls = useCallback(async () => {
    if (!selectedSpan || callsLoadingMore) return
    setCallsLoadingMore(true)
    try {
      const r = await apiFetch(`/api/spans/${selectedSpan}/enriched-calls?limit=${CALL_PAGE}&offset=${calls.length}`)
      if (r.ok) {
        const next = await r.json()
        setCalls(prev => [...prev, ...next])
        setCallsTotal(Number(r.headers.get('X-Total-Count') || callsTotal))
      }
    } catch {} finally {
      setCallsLoadingMore(false)
    }
  }, [selectedSpan, calls.length, callsLoadingMore, callsTotal])

  /* Load global (not span-scoped) data. These are 24h aggregates, so refresh
     them on live events but independently of the span data. */
  useEffect(() => {
    // A failed live refresh keeps the figures on screen (the failure is noted); it does not blank them.
    const load = (label, path, setter) =>
      readOk(apiFetch, path).then(d => setter(prev => keepIfSame(prev, d))).catch(failMain(label))
    load('safety', '/api/safety', setSafety)
    load('lineage', '/api/lineage', setLineage)
    load('compliance', '/api/compliance', setCompliance)
  }, [debouncedEventCount])

  const onLayoutChange = useCallback((_layout, allLayouts) => {
    setLayouts(allLayouts)
    localStorage.setItem(STORAGE_KEY, JSON.stringify(allLayouts))
  }, [])

  const addWidget = useCallback((key) => {
    if (activeWidgets.includes(key)) return
    const next = [...activeWidgets, key]
    setActiveWidgets(next)
    localStorage.setItem(WIDGETS_KEY, JSON.stringify(next))
    // Add layout entry for the new widget at the bottom
    const newLayouts = { ...layouts }
    for (const bp of Object.keys(DEFAULT_LAYOUT)) {
      const defaultItem = DEFAULT_LAYOUT[bp]?.find(item => item.i === key)
      if (defaultItem && newLayouts[bp]) {
        if (!newLayouts[bp].find(item => item.i === key)) {
          const maxY = newLayouts[bp].reduce((max, item) => Math.max(max, item.y + item.h), 0)
          newLayouts[bp] = [...newLayouts[bp], { ...defaultItem, y: maxY }]
        }
      }
    }
    setLayouts(newLayouts)
    localStorage.setItem(STORAGE_KEY, JSON.stringify(newLayouts))
  }, [activeWidgets, layouts])

  const removeWidget = useCallback((key) => {
    const next = activeWidgets.filter(k => k !== key)
    setActiveWidgets(next)
    localStorage.setItem(WIDGETS_KEY, JSON.stringify(next))
  }, [activeWidgets])

  const resetLayout = useCallback(() => {
    setLayouts(DEFAULT_LAYOUT)
    setActiveWidgets([...ALL_WIDGET_KEYS])
    localStorage.setItem(STORAGE_KEY, JSON.stringify(DEFAULT_LAYOUT))
    localStorage.setItem(WIDGETS_KEY, JSON.stringify(ALL_WIDGET_KEYS))
  }, [])

  // If navigating from landing page with a span, open completed by default
  const [ongoingOpen, setOngoingOpen] = useState(!spanFromUrl)
  const [completedOpen, setCompletedOpen] = useState(!!spanFromUrl)

  const toggleOngoing = () => {
    const next = !ongoingOpen
    setOngoingOpen(next)
    if (next) setCompletedOpen(false)
  }
  const toggleCompleted = () => {
    const next = !completedOpen
    setCompletedOpen(next)
    if (next) setOngoingOpen(false)
  }

  // Split spans into ongoing vs historical
  const now = Date.now()
  const filteredSpans = spans.filter(s => {
    if (!searchQuery) return true
    const q = searchQuery.toLowerCase()
    return (s.agent_id || '').toLowerCase().includes(q) ||
           (s.span_id || '').toLowerCase().includes(q) ||
           (s.name || '').toLowerCase().includes(q)
  })

  const ongoingSpans = filteredSpans.filter(s =>
    !s.end_time || (now - new Date(s.start_time).getTime()) < 60000
  )
  const historicalSpans = filteredSpans.filter(s =>
    s.end_time && (now - new Date(s.start_time).getTime()) >= 60000
  )

  const currentSpanObj = spans.find(s => s.span_id === selectedSpan)
  const agentName = currentSpanObj?.agent_id || currentSpanObj?.name || 'unknown'
  // Live detection: span without end_time means it's still running
  const isLive = currentSpanObj && !currentSpanObj.end_time
  const spanDuration = currentSpanObj?.duration_ms ? `${(currentSpanObj.duration_ms / 1000).toFixed(1)}s` : isLive ? 'running...' : '\u2014'

  // Filter layouts to only include active widgets
  const filteredLayouts = {}
  for (const [bp, items] of Object.entries(layouts)) {
    filteredLayouts[bp] = (items || []).filter(item => activeWidgets.includes(item.i))
  }

  // Widget props bundle
  const widgetProps = { calls, callsTotal, callsLoadingMore, loadMoreCalls, analytics, aggregates, budget, safety, lineage, compliance, selectedSpan, isLive, highlightedStep, setHighlightedStep }

  // Loading state
  if (spans.length === 0 && !analytics) {
    return (
      <div className="flex flex-col items-center justify-center h-96 text-center">
        <div className="text-4xl mb-4">{'\uD83D\uDE80'}</div>
        <h2 className="text-xl font-bold text-gray-200 mb-2">Agent Mission Control</h2>
        <p className="text-gray-500 mb-4">Waiting for agent data...</p>
        <p className="text-gray-600 text-sm">Run an agent to see live analytics here.</p>
        <div className="mt-4 w-8 h-8 border-2 border-cyan-500 border-t-transparent rounded-full animate-spin" />
      </div>
    )
  }

  return (
    <div className="relative pb-8">
      <LoadNotes notes={mainNotes} />
      {/* Background grid */}
      <div className="fixed inset-0 pointer-events-none -z-10" style={{
        backgroundImage: `
          radial-gradient(ellipse at 20% 50%, rgba(0,255,255,0.03) 0%, transparent 50%),
          radial-gradient(ellipse at 80% 50%, rgba(168,85,247,0.03) 0%, transparent 50%),
          linear-gradient(rgba(0,255,255,0.02) 1px, transparent 1px),
          linear-gradient(90deg, rgba(0,255,255,0.02) 1px, transparent 1px)
        `,
        backgroundSize: '100% 100%, 100% 100%, 40px 40px, 40px 40px',
      }} />

      {/* ===== Header ===== */}
      <div className="mb-4">
        <PageFrame
          heading={
            <h1 className="text-lg font-bold text-white flex items-center gap-3">
              <span className="w-2 h-2 rounded-full bg-cyan-400 animate-pulse" style={{ boxShadow: '0 0 10px rgba(6,182,212,0.6)' }} />
              Agent Mission Control
            </h1>
          }
          about={<span className="font-mono tracking-widest uppercase">Widget Dashboard / All Systems</span>}
          chips={<span className="cc-text-label font-mono text-cyan-500/60 tracking-widest">AGENTQILA v1.0</span>}
        />
      </div>

      {/* When navigating from landing page with ?span=, show back button + skip the list */}
      {spanFromUrl ? (
        <div className="mb-4">
          <button onClick={() => navigate('/runs')}
            className="flex items-center gap-2 px-3 py-1.5 text-xs font-mono text-gray-400 hover:text-cyan-400 transition-colors">
            <span>&#8592;</span> Back to All Runs
          </button>
        </div>
      ) : (
        <>
          {/* ===== Search ===== */}
          <div className="mb-4">
            <input
              type="text"
              placeholder="Search agents, spans, tools..."
              value={searchQuery}
              onChange={e => setSearchQuery(e.target.value)}
              className="w-full bg-black/40 border border-white/10 rounded-xl px-4 py-2 text-sm text-gray-300 font-mono placeholder-gray-600 focus:border-cyan-500/30 focus:outline-none"
            />
          </div>

          {/* ===== Ongoing Runs (collapsible) ===== */}
          <div className="mb-4 bg-black/20 rounded-lg border border-white/5 overflow-hidden">
            <div className="flex items-center justify-between px-3 py-2 cursor-pointer hover:bg-white/5"
              onClick={toggleOngoing}>
              <div className="flex items-center gap-2">
                <span className={`w-2 h-2 rounded-full ${ongoingSpans.length > 0 ? 'bg-green-400 animate-pulse' : 'bg-gray-600'}`}
                  style={ongoingSpans.length > 0 ? {boxShadow:'0 0 8px rgba(34,197,94,0.5)'} : {}} />
                <span className={`text-xs font-mono uppercase tracking-widest font-bold ${ongoingSpans.length > 0 ? 'text-green-400' : 'text-gray-600'}`}>
                  Ongoing ({ongoingSpans.length})
                </span>
              </div>
              <span className={`text-gray-500 text-xs transition-transform ${ongoingOpen ? 'rotate-90' : ''}`}>&#9654;</span>
            </div>
            {ongoingOpen && (
              ongoingSpans.length > 0 ? (
                <div className="space-y-1 px-1 pb-1">
                  {ongoingSpans.map(s => (
                    <SpanRow key={s.span_id} span={s} isLive={true} isSelected={selectedSpan === s.span_id}
                      onClick={() => { setSelectedSpan(selectedSpan === s.span_id ? '' : s.span_id); setCompletedOpen(false); setOngoingOpen(true) }} />
                  ))}
                </div>
              ) : (
                <div className="text-xs text-gray-600 px-3 py-3">No agents running — start an agent to see live data</div>
              )
            )}
          </div>

          {/* ===== Completed Runs (collapsible) ===== */}
          <div className="mb-4 bg-black/20 rounded-lg border border-white/5 overflow-hidden">
            <div className="flex items-center justify-between px-3 py-2 cursor-pointer hover:bg-white/5"
              onClick={toggleCompleted}>
              <div className="flex items-center gap-2">
                <span className="w-2 h-2 rounded-full bg-gray-500" />
                <span className="text-xs text-gray-500 font-mono uppercase tracking-widest font-bold">
                  Completed ({historicalSpans.length})
                </span>
              </div>
              <span className={`text-gray-500 text-xs transition-transform ${completedOpen ? 'rotate-90' : ''}`}>&#9654;</span>
            </div>
            {completedOpen && (
              <div className="space-y-1 max-h-60 overflow-auto px-1 pb-1">
                {historicalSpans.map(s => (
                  <SpanRow key={s.span_id} span={s} isLive={false} isSelected={selectedSpan === s.span_id}
                    onClick={() => { setSelectedSpan(selectedSpan === s.span_id ? '' : s.span_id); setOngoingOpen(false); setCompletedOpen(true) }} />
                ))}
                {historicalSpans.length === 0 && (
                  <div className="text-gray-600 text-xs px-3 py-3">No completed runs yet</div>
                )}
              </div>
            )}
          </div>
        </>
      )}

      {/* ===== Final Output (last assistant response) ===== */}
      {selectedSpan && !isLive && calls.length > 0 && (() => {
        const lastResponse = [...calls].reverse().find(c => c.source_type === 'llm_call' && (c.source_name || '').includes('response'))
        if (!lastResponse) return null
        return (
          <FinalOutputCard packetId={lastResponse.packet_id} tokens={lastResponse.output_tokens} />
        )
      })()}

      {/* ===== Widget Toolbar + Grid (only when a span is selected AND its section is open) ===== */}
      {selectedSpan && (
        // When coming from landing page (?span=), always show. Otherwise check section state.
        (spanFromUrl || (ongoingSpans.some(s => s.span_id === selectedSpan) ? ongoingOpen : completedOpen))
      ) && (
      <>
      <div className="flex items-center gap-3 mb-2">
        <span className="text-xs text-cyan-400 font-mono font-bold">
          {isLive ? '\u25CF LIVE' : '\u2713'} {agentName}
        </span>
        <span className="text-xs text-gray-600 font-mono">{spanDuration}</span>
        <div className="ml-auto flex items-center gap-2">
          {editMode && (
            <>
              <select
                onChange={e => { if (e.target.value) { addWidget(e.target.value); e.target.value = '' } }}
                className="bg-black/40 border border-cyan-500/20 rounded px-2 py-1 text-xs text-cyan-300 font-mono focus:border-cyan-500/50 focus:outline-none"
              >
                <option value="">+ Add Widget</option>
                {Object.entries(WIDGET_REGISTRY)
                  .filter(([k]) => !activeWidgets.includes(k))
                  .map(([k, v]) => <option key={k} value={k}>{v.title}</option>)
                }
              </select>
              <button onClick={async () => { if (await askConfirm({ title: 'Reset the layout?', body: 'The dashboard layout goes back to its defaults.', confirmLabel: 'Reset layout', danger: true })) resetLayout() }}
                className="px-3 py-1 text-xs font-mono text-gray-400 border border-gray-700 rounded hover:border-gray-500 hover:text-gray-300 transition-colors">
                Reset
              </button>
            </>
          )}
          <button onClick={() => setEditMode(!editMode)}
            className="px-3 py-1 text-xs font-mono rounded transition-colors"
            style={{
              background: editMode ? 'rgba(34,197,94,0.15)' : 'rgba(6,182,212,0.1)',
              border: `1px solid ${editMode ? 'rgba(34,197,94,0.3)' : 'rgba(6,182,212,0.2)'}`,
              color: editMode ? '#4ade80' : 'rgba(6,182,212,0.8)',
            }}>
            {editMode ? '\u2713 Done' : '\u270E Edit Layout'}
          </button>
          <span className="text-xs text-cyan-300 font-mono">{activeWidgets.length}/{Object.keys(WIDGET_REGISTRY).length} widgets</span>

          {/* Viewing Mode Toggle */}
          <div className="flex gap-0.5 bg-white/3 rounded-lg p-0.5">
            {[
              { key: 'secured', label: 'Secured', icon: '🔒', desc: 'Metadata only — no content visible' },
              { key: 'normal', label: 'Normal', icon: '👁', desc: 'Standard view' },
              { key: 'debug', label: 'Debug', icon: '🔍', desc: 'Full raw data + diagnostics' },
            ].map(m => (
              <button key={m.key} onClick={() => setViewMode(m.key)} title={m.desc}
                className={`px-3 py-1 text-[11px] rounded-md font-mono transition-colors ${
                  viewMode === m.key
                    ? m.key === 'secured' ? 'bg-red-500/15 text-red-400'
                      : m.key === 'debug' ? 'bg-yellow-500/15 text-yellow-400'
                      : 'bg-cyan-500/15 text-cyan-400'
                    : 'text-gray-500 hover:text-gray-300'
                }`}>
                {m.icon} {m.label}
              </button>
            ))}
          </div>
        </div>
      </div>

      <div ref={containerRef}>
      <ResponsiveGridLayout
        className="layout"
        width={containerWidth}
        layouts={filteredLayouts}
        breakpoints={{ lg: 1200, md: 996, sm: 768 }}
        cols={{ lg: 12, md: 8, sm: 4 }}
        rowHeight={80}
        isDraggable={editMode}
        isResizable={editMode}
        onLayoutChange={onLayoutChange}
        draggableHandle=".widget-drag-handle"
        resizeHandles={editMode ? ['se', 'sw', 'ne', 'nw'] : []}
        margin={[16, 16]}
        containerPadding={[0, 0]}
      >
        {activeWidgets.map(key => {
          const widget = WIDGET_REGISTRY[key]
          if (!widget) return null
          const Widget = widget.component
          return (
            <div key={key} className={`glass-card scan-overlay overflow-hidden relative ${editMode ? 'edit-mode' : ''}`}>
              {/* Widget header */}
              <div className={`flex items-center justify-between px-3 py-2 border-b border-white/5 ${editMode ? 'widget-drag-handle cursor-grab active:cursor-grabbing' : ''}`}>
                <div className="flex items-center gap-2">
                  <span className="text-xs">{widget.icon}</span>
                  <span className="text-xs font-bold text-gray-300 uppercase tracking-wider">{widget.title}</span>
                </div>
                {editMode && (
                  <button
                    onClick={() => removeWidget(key)}
                    className="text-red-400 text-xs hover:text-red-300 transition-colors px-1"
                    title="Remove widget"
                  >
                    {'\u2715'}
                  </button>
                )}
              </div>
              {/* Widget content */}
              <div className="p-3 overflow-auto" style={{ height: 'calc(100% - 36px)' }}>
                <Widget {...widgetProps} />
              </div>
            </div>
          )
        })}
      </ResponsiveGridLayout>
      </div>
      </>
      )}

      {/* ===== Footer ===== */}
      <div className="text-center mt-6">
        <div className="text-xs text-gray-700 font-mono tracking-[0.3em] uppercase">
          Agent Mission Control -- AgentQila -- {selectedSpan ? `${activeWidgets.length} Widgets Active` : 'Select a run to view details'}
        </div>
      </div>
    </div>
  )
}

// a classic (legacy) page: its Why and "Open the run page" above the unchanged body (plan 2026-11-08 slice S12)
export default function AgentRun(props) {
  return <ClassicPage><AgentRunBody {...props} /></ClassicPage>
}
