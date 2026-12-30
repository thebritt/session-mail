// The Session Mail pane, and the live status reports that feed it. Rules live in session_mail.store.
import { atom, read, update } from 'claude-code'
import type { EngineInterface, Register, SessionState } from 'claude-code'

import type { Session, View } from '../types'

const PANE = 'session-mail'
const TITLE = 'Session Mail'
const MAIL: string[] = {{MAIL_ARRAY_TS}}
const EMPTY: View = { sessions: [], note: 'Loading…' }
const NOBODY = 'Nobody is registered. Ask a session to "register with Session Mail as" a name.'
const DOT = { you: 'warning', busy: 'success', other: 'suggestion', idle: 'inactive', off: 'inactive' } as const
const view = atom({ plugin: 'session-mail', key: 'view' } as const, EMPTY, { shape: 'view-1' })

let state: SessionState = { status: 'idle' }
let answer = ''
let isRegistered = false
let queue: Promise<unknown> = Promise.resolve()
let feed: ReturnType<EngineInterface['process']['spawn']> | undefined
let isOpen = false

// Serialized so an older state never lands after a newer one.
function report($: EngineInterface, ended?: string) {
  const { status, waitingFor = '' } = state
  const said = status === 'idle' ? answer : ''
  queue = queue.then(async () => {
    // A claude started inside another session inherits its host app id, so it must not reuse it.
    const isChild = Boolean(await $.env.get('CLAUDE_CODE_CHILD_SESSION'))
    const app = isChild ? undefined : await $.env.get('CLAUDE_CODE_HOST_SESSION_ID')
    const ran = await $.process.run(
      [...MAIL, 'state', ended ?? (await $.session.id()), app ?? '',
        ended ? 'ended' : status, await $.session.model(), waitingFor],
      { stdin: said, timeoutMs: 15000 },
    )
    isRegistered = ran.stdout.trim() !== ''
  }).catch(() => {})
  return queue
}

async function follow($: EngineInterface) {
  if (feed) return
  const mine = (feed = $.process.spawn({ argv: [...MAIL, 'watch'] }))
  let text = ''
  try {
    for await (const piece of mine) {
      if (feed !== mine) break
      if (piece.stream !== 'stdout') continue
      const lines = (text + piece.text).split('\n')
      text = lines.pop() ?? ''
      const last = lines.filter(line => line.trim()).at(-1)
      if (!last) continue
      const sessions = JSON.parse(last) as Session[]
      await update($, view, () => ({ sessions, note: sessions.length ? '' : NOBODY }))
    }
  } catch {
    // Falls through to the retry below.
  }
  if (feed !== mine) return
  feed = undefined
  if (!isOpen) return
  await update($, view, now => ({ ...now, note: 'Session Mail is not answering. Trying again…' }))
  $.clock.after(15000, () => { if (isOpen) void follow($) })
}

async function open($: EngineInterface, isAsked: boolean) {
  isOpen = true
  await $.ui.open(isAsked ? { id: PANE, title: TITLE, placement: 'full' } : { id: PANE, title: TITLE })
  void follow($)
}

export const register: Register = on => {
  on('session.start', async ($, e, next) => {
    await $.command.register({ name: 'session-mail', description: 'Show the live Session Mail status pane' })
    state = (await $.session.info()).state ?? state
    void report($)
    $.clock.every(60000, () => { if (isRegistered) void report($) })
    if (await $.store.get('isOpen')) await open($, false)
    return next(e)
  })

  on('command.run', { command: 'session-mail' }, async $ => {
    await $.store.set('isOpen', true)
    await open($, true)
    return { text: 'Session Mail opened. Escape moves it to the side. Close it to stop it from opening by itself.' }
  })

  on('ui.close', { id: PANE }, async ($, e, next) => {
    const closed = await next(e)
    if (e.origin.kind === 'person') await $.store.set('isOpen', false)
    isOpen = false
    const old = feed
    feed = undefined
    void old?.return(undefined as never).catch(() => {})
    return closed
  })

  on('session.state', async ($, e, next) => {
    state = e
    void report($)
    return next(e)
  })

  on('turn.start', async ($, e, next) => {
    if (e.agentId === undefined) answer = ''
    return next(e)
  })

  on('turn.complete', async ($, e, next) => {
    const done = await next(e)
    if (e.agentId === undefined) {
      answer = e.reason === 'answer' ? done.text.slice(-2000) : ''
      void report($)
    }
    return done
  })

  on('session.end', async ($, e, next) => {
    if (e.reason !== 'unload' && isRegistered) await report($, e.sessionId)
    return next(e)
  })

  on('ui.render', { component: 'Pane', requestId: PANE }, async ($, e) => {
    const { Box, Text } = $.ui.resolve(e)
    const { sessions, note } = await read($, view)

    return (
      <Box flexDirection="column" gap={1}>
        {sessions.map(one => {
          const meta: string[] = []
          if (one.repo || one.branch) meta.push(`${one.repo || '?'}@${one.branch || '?'}`)
          if (one.locks && one.locks.length > 0) meta.push(`${one.locks.length} lock${one.locks.length === 1 ? '' : 's'}`)
          return (
            <Box flexDirection="column">
              <Box flexDirection="row" gap={1}>
                <Text color={DOT[one.state]}>{one.state === 'off' ? '○' : '●'}</Text>
                <Text bold>{one.name}</Text>
                {one.role && <Text color="suggestion">{one.role}</Text>}
                <Text dimColor>{one.model}</Text>
              </Box>
              <Text color={one.state === 'you' ? 'warning' : 'inactive'}>{one.text}</Text>
              {meta.length > 0 && <Text dimColor>{meta.join(' · ')}</Text>}
              {one.warnings && one.warnings.length > 0 && (
                <Text color="warning">⚠ {one.warnings.join('; ')}</Text>
              )}
            </Box>
          )
        })}
        {note !== '' && <Text dimColor>{note}</Text>}
      </Box>
    )
  })
}
