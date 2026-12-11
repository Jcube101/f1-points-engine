import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { fetchWDC, fetchWCC, fetchValueLeaderboard, fetchProgression, fetchUpcomingDifficulty, fetchDrivers } from '../lib/api'
import ValueRankings from '../components/ValueRankings'
import { useSeasons } from '../hooks/useSeasons'
import { useSeasonNotStarted } from '../hooks/useSeasonNotStarted'
import {
  LineChart, Line, XAxis, YAxis, CartesianGrid, Tooltip,
  Legend, ResponsiveContainer,
} from 'recharts'

type Tab = 'wdc' | 'wcc' | 'value' | 'fixtures'

const COLORS = ['#E8002D', '#FF8000', '#3671C6', '#27F4D2', '#229971']

export default function Standings() {
  const [tab, setTab] = useState<Tab>('wdc')
  // undefined = the current season, which the API picks
  const [season, setSeason] = useState<number>()
  const seasonInfo = useSeasons()
  const viewing = season ?? seasonInfo?.current
  const currentNotStarted = useSeasonNotStarted()
  const notStarted = season === undefined && currentNotStarted

  const { data: wdc = [], isLoading: wdcLoading } = useQuery({
    queryKey: ['wdc', season],
    queryFn: () => fetchWDC(season),
  })
  const { data: wcc = [], isLoading: wccLoading } = useQuery({
    queryKey: ['wcc', season],
    queryFn: () => fetchWCC(season),
  })
  const { data: valueData = [], isLoading: valueLoading } = useQuery({
    queryKey: ['valueLeaderboard', season],
    queryFn: () => fetchValueLeaderboard(season),
  })
  const { data: progression = [] } = useQuery({
    queryKey: ['progression', season],
    queryFn: () => fetchProgression(season),
  })

  // Fixture View needs a set of driver codes to score circuit fit against —
  // use every active driver so every race gets fit data.
  const { data: allDrivers = [] } = useQuery({
    queryKey: ['allDriversForFixtures'],
    queryFn: () => fetchDrivers(),
    enabled: tab === 'fixtures',
  })
  const driverCodes = allDrivers.map((d) => d.code)

  const { data: upcomingDifficulty = [], isLoading: fixturesLoading } = useQuery({
    queryKey: ['upcomingDifficulty', driverCodes.join(',')],
    queryFn: () => fetchUpcomingDifficulty(driverCodes),
    enabled: tab === 'fixtures' && driverCodes.length > 0,
  })

  // Derive top 5 driver codes from the final round's cumulative totals
  const lastRound = progression[progression.length - 1]
  const top5Codes: string[] = lastRound
    ? Object.entries(lastRound)
        .filter(([k]) => k !== 'round' && k !== 'round_name')
        .sort(([, a], [, b]) => (b as number) - (a as number))
        .slice(0, 5)
        .map(([code]) => code)
    : []

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between">
        <h1 className="text-2xl font-bold text-white">Standings</h1>

        {/* Season toggle — has no effect on Fixture View, which always shows the
            current season's upcoming races, so it's greyed out and disabled there */}
        <div
          className="flex gap-1 bg-gray-800 rounded-lg p-1 border border-gray-700"
          title={tab === 'fixtures' ? 'Fixture View always shows the current season' : undefined}
        >
          {(seasonInfo?.seasons ?? []).map((yr) => (
            <button
              key={yr}
              onClick={() => setSeason(yr === seasonInfo?.current ? undefined : yr)}
              disabled={tab === 'fixtures'}
              className={`min-h-[44px] px-3 py-1 rounded text-sm font-medium transition-colors ${
                tab === 'fixtures'
                  ? 'text-gray-600 cursor-not-allowed'
                  : viewing === yr
                  ? 'bg-red-600 text-white'
                  : 'text-gray-400 hover:text-white'
              }`}
            >
              {yr}
            </button>
          ))}
        </div>
      </div>

      {/* Tab navigation */}
      <div className="flex gap-2 border-b border-gray-700 pb-2 overflow-x-auto scrollbar-none">
        {([
          { key: 'wdc', label: 'Drivers (WDC)' },
          { key: 'wcc', label: 'Constructors (WCC)' },
          { key: 'value', label: 'Fantasy Value' },
          { key: 'fixtures', label: 'Fixture View' },
        ] as { key: Tab; label: string }[]).map((t) => (
          <button
            key={t.key}
            onClick={() => setTab(t.key)}
            className={`min-h-[40px] px-4 py-1.5 rounded-lg text-sm font-medium whitespace-nowrap transition-colors flex-shrink-0 ${
              tab === t.key ? 'bg-red-600 text-white' : 'text-gray-400 hover:text-white'
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === 'wdc' && (
        <div className="space-y-4">
          {wdcLoading ? (
            <p className="text-gray-400 text-sm">Loading standings...</p>
          ) : wdc.length === 0 ? (
            <div className="bg-gray-800 rounded-lg p-6 text-center border border-gray-700">
              <p className="text-gray-400">
                {notStarted ? 'No WDC standings yet' : 'WDC standings unavailable right now'}
              </p>
              <p className="text-xs text-gray-600 mt-1">
                {notStarted
                  ? 'They appear after round 1.'
                  : 'The standings provider may be temporarily down — try again shortly, or see the Fantasy Value tab for the fantasy points progression chart.'}
              </p>
            </div>
          ) : (
              /* WDC table — fixed column widths (consistent across seasons), horizontal scroll on mobile */
              <div className="bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
                <div className="overflow-x-auto">
                  <table className="w-full text-sm min-w-[380px] table-fixed">
                    <colgroup>
                      <col className="w-10" />
                      <col className="w-[38%]" />
                      <col className="w-[32%]" />
                      <col className="w-[12%]" />
                      <col className="w-[10%]" />
                    </colgroup>
                    <thead className="bg-gray-700/50">
                      <tr className="text-left text-gray-400">
                        <th className="px-3 py-3 sticky left-0 z-10 bg-gray-700/90">#</th>
                        <th className="px-3 py-3 sticky left-10 z-10 bg-gray-700/90 whitespace-nowrap">Driver</th>
                        <th className="px-3 py-3 whitespace-nowrap text-xs">Team</th>
                        <th className="px-3 py-3 text-right whitespace-nowrap">Pts</th>
                        <th className="px-3 py-3 text-right whitespace-nowrap">W</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-gray-700">
                      {wdc.map((s) => (
                        <tr key={s.driver_id} className="hover:bg-gray-700/30">
                          <td className="px-3 py-3 text-gray-400 sticky left-0 z-10 bg-gray-800">{s.position}</td>
                          <td className="px-3 py-3 sticky left-10 z-10 bg-gray-800 whitespace-nowrap overflow-hidden text-ellipsis">
                            <span className="font-medium text-white">{s.driver_name}</span>
                            <span className="ml-1.5 text-xs text-gray-500 font-mono hidden sm:inline">{s.driver_code}</span>
                          </td>
                          <td className="px-3 py-3 text-gray-400 text-xs whitespace-nowrap overflow-hidden text-ellipsis">{s.team}</td>
                          <td className="px-3 py-3 text-right font-bold text-white">{s.points}</td>
                          <td className="px-3 py-3 text-right text-gray-400">{s.wins}</td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </div>
          )}
        </div>
      )}

      {tab === 'wcc' && (
        <div>
          {wccLoading ? (
            <p className="text-gray-400 text-sm">Loading...</p>
          ) : wcc.length === 0 ? (
            <div className="bg-gray-800 rounded-lg p-6 text-center border border-gray-700">
              <p className="text-gray-400">
                {notStarted ? 'No WCC standings yet' : 'WCC standings unavailable right now'}
              </p>
              <p className="text-xs text-gray-600 mt-1">
                {notStarted
                  ? 'They appear after round 1.'
                  : 'The standings provider may be temporarily down — try again shortly.'}
              </p>
            </div>
          ) : (
            <div className="bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
              <div className="overflow-x-auto">
                <table className="w-full text-sm min-w-[320px] table-fixed">
                  <colgroup>
                    <col className="w-10" />
                    <col className="w-[70%]" />
                    <col className="w-[12%]" />
                    <col className="w-[10%]" />
                  </colgroup>
                  <thead className="bg-gray-700/50">
                    <tr className="text-left text-gray-400">
                      <th className="px-3 py-3 sticky left-0 z-10 bg-gray-700/90">#</th>
                      <th className="px-3 py-3 sticky left-10 z-10 bg-gray-700/90 whitespace-nowrap">Constructor</th>
                      <th className="px-3 py-3 text-right whitespace-nowrap">Pts</th>
                      <th className="px-3 py-3 text-right whitespace-nowrap">W</th>
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-gray-700">
                    {wcc.map((s) => (
                      <tr key={s.constructor_id} className="hover:bg-gray-700/30">
                        <td className="px-3 py-3 text-gray-400 sticky left-0 z-10 bg-gray-800">{s.position}</td>
                        <td className="px-3 py-3 font-medium text-white sticky left-10 z-10 bg-gray-800 whitespace-nowrap overflow-hidden text-ellipsis">{s.constructor_name}</td>
                        <td className="px-3 py-3 text-right font-bold text-white">{s.points}</td>
                        <td className="px-3 py-3 text-right text-gray-400">{s.wins}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </div>
      )}

      {tab === 'value' && (
        <div>
          {/* Points progression chart — completed rounds only, horizontally scrollable on mobile */}
          {progression.length > 0 && (
            <div className="bg-gray-800 rounded-lg p-4 border border-gray-700 mb-4">
              <h2 className="font-semibold text-white mb-3 text-sm">
                Fantasy Points Progression — Top 5{viewing ? ` (${viewing})` : ''}
              </h2>
              <div className="overflow-x-auto overflow-y-hidden -mx-1">
                <div className="min-w-[480px] px-1">
                  <ResponsiveContainer width="100%" height={240}>
                    <LineChart data={progression} margin={{ bottom: 40 }}>
                      <CartesianGrid strokeDasharray="3 3" stroke="#374151" />
                      <XAxis
                        dataKey="round_name"
                        tick={{ fill: '#9CA3AF', fontSize: 10 }}
                        interval={0}
                        angle={-45}
                        textAnchor="end"
                        height={60}
                      />
                      <YAxis tick={{ fill: '#9CA3AF', fontSize: 11 }} />
                      <Tooltip contentStyle={{ backgroundColor: '#1F2937', border: 'none', borderRadius: '8px' }} />
                      <Legend />
                      {top5Codes.map((code, i) => (
                        <Line
                          key={code}
                          type="monotone"
                          dataKey={code}
                          stroke={COLORS[i % COLORS.length]}
                          strokeWidth={2}
                          dot={false}
                        />
                      ))}
                    </LineChart>
                  </ResponsiveContainer>
                </div>
              </div>
            </div>
          )}

          {valueLoading ? (
            <p className="text-gray-400 text-sm">Loading...</p>
          ) : (
            <div className="bg-gray-800 rounded-lg border border-gray-700 p-4">
              <p className="text-xs text-gray-500 mb-3">
                Value score = xP ÷ price ($M) based on{' '}
                {notStarted ? 'recent races' : `${viewing ?? 'this'} season performance${season ? '' : ' so far'}`}.
                Higher is better.
              </p>
              <ValueRankings entries={valueData} />
            </div>
          )}
        </div>
      )}

      {tab === 'fixtures' && (
        <div className="space-y-3">
          <p className="text-xs text-gray-500">
            Next 5 races — circuit type and driver fit scores (0–10). Green ≥ 7, amber ≥ 4, red &lt; 4.
            Always shows the current season's upcoming races (the season toggle above doesn't apply here).
          </p>
          {fixturesLoading ? (
            <p className="text-gray-400 text-sm">Loading fixtures...</p>
          ) : upcomingDifficulty.length === 0 ? (
            <div className="bg-gray-800 rounded-lg p-6 text-center border border-gray-700">
              <p className="text-gray-400">No upcoming race data available</p>
            </div>
          ) : (
            <div className="space-y-3">
              {upcomingDifficulty.map((race) => {
                const driverEntries = Object.entries(race.driver_fits)
                return (
                  <div key={race.round} className="bg-gray-800 rounded-lg border border-gray-700 overflow-hidden">
                    {/* Race header */}
                    <div className="px-4 py-3 border-b border-gray-700/50 flex items-center justify-between flex-wrap gap-2">
                      <div>
                        <p className="font-semibold text-white text-sm">{race.race_name}</p>
                        <p className="text-xs text-gray-400">Round {race.round} · {race.date}</p>
                      </div>
                      <span className={`text-xs font-medium px-2 py-0.5 rounded border ${
                        race.circuit_type === 'street'
                          ? 'border-orange-600 text-orange-400 bg-orange-900/20'
                          : race.circuit_type === 'power'
                          ? 'border-blue-600 text-blue-400 bg-blue-900/20'
                          : 'border-gray-600 text-gray-400 bg-gray-700/20'
                      }`}>
                        {race.circuit_type}
                      </span>
                    </div>

                    {/* Driver fit scores */}
                    {driverEntries.length > 0 ? (
                      <div className="px-4 py-3 overflow-x-auto">
                        <div className="flex gap-3 min-w-max">
                          {driverEntries
                            .sort(([, a], [, b]) => (b as number) - (a as number))
                            .map(([code, score]) => {
                              const s = score as number
                              const color = s >= 7 ? 'text-green-400 bg-green-900/20 border-green-700'
                                : s >= 4 ? 'text-yellow-400 bg-yellow-900/20 border-yellow-700'
                                : 'text-red-400 bg-red-900/20 border-red-700'
                              return (
                                <div key={code} className={`flex flex-col items-center px-2 py-1.5 rounded border min-w-[52px] ${color}`}>
                                  <span className="text-xs font-mono font-bold">{code}</span>
                                  <span className="text-xs font-medium mt-0.5">{s.toFixed(1)}</span>
                                </div>
                              )
                            })}
                        </div>
                      </div>
                    ) : (
                      <p className="px-4 py-3 text-xs text-gray-500">No fit data for this race</p>
                    )}
                  </div>
                )
              })}
            </div>
          )}
        </div>
      )}
    </div>
  )
}
