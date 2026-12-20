import React from 'react'

/* Left rail of a vertical timeline row: the time column, the dot and the line down to the next row.
   Shared by the classic Agent Run span timeline (TimelineNode) and the run page's Timeline tab. */
export default function TimelineRail({ time, title = '', color, filled = false, isLast = false, onClick = null, width = 'w-24' }) {
  return (
    <>
      <div className={`${width} flex-shrink-0 text-right pt-2`} title={title}>
        <span className="text-xs font-mono text-cyan-500 font-bold">{time}</span>
      </div>
      <div className="flex flex-col items-center w-6 flex-shrink-0">
        <div className={`w-3.5 h-3.5 rounded-full border-2 flex-shrink-0 mt-2 transition-all${onClick ? ' cursor-pointer' : ''}`}
          style={{
            borderColor: color,
            background: filled ? color : 'transparent',
            boxShadow: filled ? `0 0 10px ${color}50` : 'none',
          }}
          onClick={onClick || undefined} />
        {!isLast && <div className="w-px flex-1 bg-white/10 group-hover:bg-white/20 transition-colors" />}
      </div>
    </>
  )
}
