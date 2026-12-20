// Line icons for the sidebar, keyed by the two-letter code shell.js gives each item. An unknown code falls back to the
// code itself, so a new item never renders blank.
const PATHS = {
  OV: 'M3 12l9-8 9 8M5 10v10h5v-6h4v6h5V10',
  SM: 'M5 4h4v4H5zM15 4h4v4h-4zM10 16h4v4h-4zM9 6h6M7 8v3l5 5M17 8v3l-5 5',
  RU: 'M4 6h16M4 12h16M4 18h10',
  SE: 'M7 11V8a5 5 0 0110 0v3M5 11h14v10H5zM12 15v3',
  PV: 'M12 3l8 3v6c0 4.5-3.2 8-8 9-4.8-1-8-4.5-8-9V6zM9.5 12a2.5 2.5 0 015 0v2h-5z',
  FS: 'M4 20V10M10 20V4M16 20v-8M22 20H2',
  GD: 'M12 3l8 3v6c0 4.5-3.2 8-8 9-4.8-1-8-4.5-8-9V6z',
  PG: 'M8 5v14l11-7z',
  DB: 'M9 9a3 3 0 016 0v6a3 3 0 01-6 0zM4 12h3M17 12h3M12 3v3',
  ST: 'M4 7h10M18 7h2M4 17h2M10 17h10M14 5v4M8 15v4',
  EX: 'M3 7l2-2h5l2 2h9v12H3z',
  AD: 'M12 3l8 3v6c0 4.5-3.2 8-8 9-4.8-1-8-4.5-8-9V6zM9 12l2 2 4-4',
  US: 'M12 11a4 4 0 100-8 4 4 0 000 8zM4 21c0-4 3.5-6 8-6s8 2 8 6',
  NS: 'M3 6h18M3 12h18M3 18h18M7 3v18',
  GR: 'M15 7a4 4 0 11-8 0 4 4 0 018 0zM3 21v-1a6 6 0 0112 0v1M17 3a4 4 0 010 8M21 21v-1a6 6 0 00-4-5.6',
  BU: 'M12 3v18M16 7H10a3 3 0 000 6h4a3 3 0 010 6H8',
  AU: 'M7 3h8l4 4v14H7zM15 3v4h4M10 12h6M10 16h6',
  CT: 'M4 5c0-1.1 3.6-2 8-2s8 .9 8 2-3.6 2-8 2-8-.9-8-2zM4 5v14c0 1.1 3.6 2 8 2s8-.9 8-2V5',
  TL: 'M14 6a4 4 0 005 5l-9 9a2 2 0 01-3-3l9-9a4 4 0 00-2-2z',
  HM: 'M3 3h5v5H3zM10 3h5v5h-5zM17 3h4v5h-4zM3 10h5v5H3zM10 10h5v5h-5zM3 17h5v4H3zM17 10h4v5h-4z',
  LN: 'M6 3v12M6 15a3 3 0 100 6 3 3 0 000-6zM18 3a3 3 0 100 6 3 3 0 000-6zM18 9a9 9 0 01-9 9',
  CF: 'M4 6h16M4 12h16M4 18h16M8 4v4M16 10v4M10 16v4',
  TE: 'M3 12h4l3-8 4 16 3-8h4',
  AA: 'M4 20V10M10 20V4M16 20v-8M22 20H2M3 6l5-3 5 4 6-4',
  TD: 'M9 11l3 3 8-8M20 12v7a2 2 0 01-2 2H6a2 2 0 01-2-2V7a2 2 0 012-2h9',
  AP: 'M9 11l3 3 8-8M20 12v7a2 2 0 01-2 2H6a2 2 0 01-2-2V7a2 2 0 012-2h9M8 16h4',
  AT: 'M21 12.5l-8.5 8.5a5 5 0 01-7-7L14 5.5a3.5 3.5 0 015 5L10.5 19a2 2 0 01-3-3L15 8.5',
  PJ: 'M3 7l2-2h5l2 2h9v12H3zM8 12h8M8 15h5',
  AG: 'M12 3v3M7 8h10a2 2 0 012 2v7a2 2 0 01-2 2H7a2 2 0 01-2-2v-7a2 2 0 012-2zM9 13h.01M15 13h.01',
}

export default function NavIcon({ code }) {
  const d = PATHS[code]
  if (!d) return <span aria-hidden="true" className="text-[9px] font-bold font-mono">{code}</span>
  return (
    <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" strokeWidth="1.7"
      strokeLinecap="round" strokeLinejoin="round" aria-hidden="true" data-icon={code}><path d={d} /></svg>
  )
}
