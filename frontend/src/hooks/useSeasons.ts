import { useQuery } from '@tanstack/react-query'
import { fetchSeasons } from '../lib/api'

/** The current season and every season with data; undefined until loaded. */
export function useSeasons() {
  const { data } = useQuery({ queryKey: ['seasons'], queryFn: fetchSeasons, staleTime: 60 * 60 * 1000 })
  return data ?? undefined
}
