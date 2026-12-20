export default function EstimatedBadge({ method }) {
  if (!method || method === 'rust_compiler') return null
  return (
    <span
      className="ml-1 px-1.5 py-0.5 cc-text-label font-medium bg-yellow-500/20 text-yellow-400 rounded"
      title={`Token count estimated via ${method}`}
    >
      est.
    </span>
  )
}
