import { useQuery } from '@tanstack/react-query'
import { fetchRaces } from '../lib/api'

/** True while every race of the current season is still ahead, so no standings exist yet. */
export function useSeasonNotStarted(): boolean {
  const { data: races = [] } = useQuery({ queryKey: ['races'], queryFn: () => fetchRaces() })
  const today = new Date().toISOString().slice(0, 10)
  return races.length > 0 && races.every((r) => r.date > today)
}
