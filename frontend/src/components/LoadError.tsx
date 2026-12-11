/** Message shown in place of data that failed to load, with a way to try again. */
interface Props {
  message: string
  onRetry: () => void
}

export default function LoadError({ message, onRetry }: Props) {
  return (
    <div
      role="alert"
      className="flex items-center justify-between gap-3 rounded-lg border border-red-900 bg-red-950/30 p-3"
    >
      <p className="text-sm text-red-400">{message}</p>
      <button
        type="button"
        onClick={onRetry}
        className="min-h-[44px] flex-shrink-0 rounded-lg bg-red-600 px-4 text-sm font-medium text-white transition-colors hover:bg-red-500"
      >
        Retry
      </button>
    </div>
  )
}
