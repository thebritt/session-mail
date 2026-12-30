export type Session = {
  name: string
  role?: string
  model: string
  state: 'you' | 'busy' | 'other' | 'idle' | 'off'
  text: string
  repo?: string
  branch?: string
  worktree?: string
  locks?: string[]
  warnings?: string[]
}
export type View = { sessions: Session[]; note: string }

declare module 'claude-code' {
  interface PluginState {
    'session-mail': { view: Shaped<View> }
  }
}
