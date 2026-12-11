/** Pulsing placeholder shown while data loads. Size it with Tailwind classes. */
export default function Skeleton({ className = '' }: { className?: string }) {
  return <span aria-hidden className={`block animate-pulse rounded bg-gray-700 ${className}`} />
}
