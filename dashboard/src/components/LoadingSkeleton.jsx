export default function LoadingSkeleton({ rows = 3 }) {
  return (
    <div className="animate-pulse space-y-3">
      {Array.from({ length: rows }).map((_, i) => (
        <div key={i} className="h-4 bg-cc-surface-2 rounded w-full" style={{ width: `${80 - i * 15}%` }} />
      ))}
    </div>
  )
}
