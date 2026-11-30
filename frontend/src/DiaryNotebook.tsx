import { useEffect, useRef, useState } from 'react'
import { api, ApiError, errorMessage, operationId } from './api'

type DiaryWord = { word_id?: string; speaker: 'qiaosheng' | 'jiaming'; text: string }
type PinSummary = { total: number; qiaosheng: number; limit: number; qiaosheng_limit: number }
type Diary = {
  memory_id: string; original_title: string; text: string; excerpt?: string
  author: string; authored_by?: string; written_date: string; created_at: string; updated_at: string
  version: number; pinned: boolean; our_words?: DiaryWord[]; pin_summary?: PinSummary
}
type DiaryPage = { items: Diary[]; next_cursor?: Record<string, string> | null; pin_summary: PinSummary }
const AUTHORS: Record<string, string> = { qiaosheng: '宿主用户', jiaming: 'char', unknown: '作者待核实' }
const button = 'rounded-full border border-[#d9c995] px-3 py-1.5 text-sm text-[#1f3a68] disabled:opacity-40'
const field = 'w-full rounded-lg border border-[#e6dcc3] bg-[#fffdf7] px-3 py-2 text-sm text-[#33405f] outline-none focus:border-[#a8862c]'

// Only an explicit rejection proves a write did not commit. Transport failures
// keep the submitted payload and key until that same operation is confirmed.
const definiteRejection = (error: unknown) => error instanceof ApiError &&
  /^(SCHEMA_VIOLATION|INVALID_.*|VERSION_CONFLICT|ORIGINAL_TITLE_.*|DIARY_(TEXT_REQUIRED|DATE_IMMUTABLE|CATEGORY_IMMUTABLE|FIELD_NOT_ALLOWED|OWNER_HOST_REQUIRED|NOT_ACTIVE)|FORBIDDEN|UNAUTHORIZED|UNAUTHENTICATED|NOT_FOUND|OWNER_MISMATCH|LEGACY_CONTENT_GAP|IDEMPOTENCY_(KEY_REQUIRED|CONFLICT)|RATE_LIMITED|QUOTA_EXCEEDED|MARIPOSA_NOT_CONFIGURED|bad_request)$/.test(error.code)

function PinCount({ summary }: { summary?: PinSummary }) {
  return <p className="text-xs leading-relaxed text-[#8a7a52]">
    {summary ? `开窗日记 ${summary.total}/${summary.limit} 条，其中宿主用户 ${summary.qiaosheng}/${summary.qiaosheng_limit} 条。` : '开窗日记最多 10 条，其中宿主用户最多 5 条。'}
    char的日记没有单独名额限制。取消 pin 只移出开窗包，日记仍保留。
  </p>
}

function DiaryEditor({ diary, onSaved, onCancel }: {
  diary?: Diary; onSaved: (entry: Diary) => void; onCancel: () => void
}) {
  const [record, setRecord] = useState(diary)
  const [title, setTitle] = useState(diary?.original_title || '')
  const [text, setText] = useState(diary?.text || '')
  const [words, setWords] = useState<DiaryWord[]>((diary?.our_words || []).map(word => ({ ...word })))
  const [version, setVersion] = useState(diary?.version)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [conflict, setConflict] = useState(false)
  const [latest, setLatest] = useState<Diary | null>(null)
  const [recovery, setRecovery] = useState<'unknown' | 'stale' | null>(null)
  const [savedId, setSavedId] = useState<string | null>(null)
  const inflight = useRef(false)
  const attempt = useRef<{ payload: string; key: string; capability: string } | null>(null)
  const locked = busy || recovery !== null
  const updateWord = (index: number, patch: Partial<DiaryWord>) =>
    setWords(previous => previous.map((word, i) => i === index ? { ...word, ...patch } : word))
  const loadLatest = async () => {
    const target = savedId || record?.memory_id
    if (!target || inflight.current || recovery === 'unknown') return
    inflight.current = true; setBusy(true)
    try {
      const fresh = await api<Diary>('memory.diary.get', { memory_id: target })
      if (fresh?.memory_id !== target || !Number.isInteger(fresh.version)) throw new Error('日记读取结果不完整，请重试。')
      setLatest(fresh); setRecord(fresh); setVersion(fresh.version); setConflict(false)
      setRecovery(null); setSavedId(null); attempt.current = null
      setError('已读取现有日记。你的草稿仍保留，请对照下方内容后再保存；后续修改会写入这一篇日记。')
    } catch (e) { setError(errorMessage(e)) }
    finally { inflight.current = false; setBusy(false) }
  }
  const save = async () => {
    if (inflight.current || conflict || recovery === 'stale') return
    if (recovery !== 'unknown') {
      if (!title.trim() || !text.trim()) { setError('请填写标题和正文。'); return }
      if (words.some(word => !word.text.trim())) { setError('请填写每句话，或移除空白行。'); return }
      const args = {
        ...(record ? { memory_id: record.memory_id, expected_version: version } : {}),
        original_title: title.trim(), text: text.trim(),
        our_words: words.map(({ word_id, speaker, text: value }) => ({ ...(word_id ? { word_id } : {}), speaker, text: value.trim() })),
      }
      const payload = JSON.stringify(args)
      if (attempt.current?.payload !== payload) attempt.current = {
        payload, key: operationId('ui-diary'), capability: record ? 'memory.diary.update' : 'memory.diary.create',
      }
    }
    const submitted = attempt.current
    if (!submitted) return
    inflight.current = true; setBusy(true); setError('')
    try {
      const saved = await api<Diary>(submitted.capability, JSON.parse(submitted.payload), submitted.key)
      if (!saved || typeof saved.memory_id !== 'string' || !Number.isInteger(saved.version)) throw new Error('日记保存回应不完整。')
      attempt.current = null; setRecovery(null); onSaved(saved)
    } catch (e) {
      if (e instanceof ApiError && e.code === 'OPERATION_REPLAY_STALE') {
        const target = typeof e.detail.memory_id === 'string' ? e.detail.memory_id : record?.memory_id
        setSavedId(target || null); setRecovery('stale')
        setError('这次保存已经完成，日记随后又有修改。请读取现有日记核对；你的草稿仍保留。')
      } else if (definiteRejection(e)) {
        attempt.current = null; setRecovery(null); setError(errorMessage(e))
        if (e instanceof ApiError && e.code === 'VERSION_CONFLICT') setConflict(true)
      } else {
        setRecovery('unknown')
        setError('暂时无法确认是否保存成功，内容已保留。请点击「重试确认」，确认这次保存后再编辑。')
      }
    } finally { inflight.current = false; setBusy(false) }
  }
  return <form className="space-y-3 rounded-xl border border-[#e6dcc3] bg-[#fbf6e8] p-4" onSubmit={e => { e.preventDefault(); void save() }}>
    <h3 className="serif text-lg text-[#1f3a68]">{record ? '编辑日记' : '写今天的日记'}</h3>
    <p className="text-xs text-[#8a7a52]">{record ? `最初写于 ${record.written_date}，作者和写入日保留。` : '保存时记录今天的日期（上海时间）。可以回忆过去，不能补填写入日期。'}</p>
    <label className="block text-sm text-[#1f3a68]">标题<input aria-label="日记标题" className={`${field} mt-1`} maxLength={30} value={title} onChange={e => setTitle(e.target.value)} disabled={locked} required /></label>
    <label className="block text-sm text-[#1f3a68]">正文<textarea aria-label="日记正文" className={`${field} mt-1 min-h-[180px] resize-y`} value={text} onChange={e => setText(e.target.value)} disabled={locked} required /></label>
    <fieldset disabled={locked} className="space-y-2">
      <legend className="mb-2 text-sm text-[#1f3a68]">我们的话（可选，不需要绑定原文）</legend>
      {words.map((word, i) => <div key={word.word_id || `new-${i}`} className="space-y-1 rounded-lg border border-[#e6dcc3] p-2">
        <div className="flex items-center gap-2">
          <select aria-label={`第 ${i + 1} 句话的说话人`} className={field} value={word.speaker} onChange={e => updateWord(i, { speaker: e.target.value as DiaryWord['speaker'] })}>
            <option value="qiaosheng">宿主用户</option><option value="jiaming">char</option>
          </select>
          <button type="button" className="shrink-0 text-xs text-[#8a7a52] underline" onClick={() => setWords(previous => previous.filter((_, n) => n !== i))}>移除这句话</button>
        </div>
        <textarea aria-label={`第 ${i + 1} 句话`} className={field} rows={2} value={word.text} onChange={e => updateWord(i, { text: e.target.value })} />
      </div>)}
      <button type="button" className={button} onClick={() => setWords(previous => [...previous, { speaker: 'qiaosheng', text: '' }])}>添加一句话</button>
    </fieldset>
    {error && <p role="alert" className="text-sm text-[#a8622c]">{error}</p>}
    {conflict && <button type="button" disabled={busy} className={button} onClick={() => void loadLatest()}>读取新版本，保留草稿</button>}
    {recovery === 'stale' && savedId && <button type="button" disabled={busy} className={button} onClick={() => void loadLatest()}>读取已保存日记，保留草稿</button>}
    {latest && <details className="text-sm text-[#5a6480]" open><summary>对照最新版本：{latest.original_title}</summary><p className="whitespace-pre-wrap">{latest.text}</p>{latest.our_words?.map((word, i) => <p key={word.word_id || i}>{AUTHORS[word.speaker]}：{word.text}</p>)}</details>}
    <div className="flex flex-wrap gap-2">
      <button type="submit" disabled={busy || conflict || recovery === 'stale'} className={`${button} bg-[#1f3a68] text-[#fffdf7]`}>{busy ? '保存中…' : recovery === 'unknown' ? '重试确认' : '保存日记'}</button>
      <button type="button" disabled={locked} className={button} onClick={onCancel}>取消</button>
    </div>
  </form>
}

export function DiaryDetail({ memoryId, onChanged, onClose }: {
  memoryId: string; onChanged: () => void | Promise<void>; onClose?: () => void
}) {
  const [diary, setDiary] = useState<Diary | null>(null)
  const [editing, setEditing] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const sequence = useRef(0)
  const pinAttempt = useRef<{ pinned: boolean; key: string } | null>(null)
  const inflight = useRef(false)
  const load = async () => {
    const seq = ++sequence.current
    setBusy(true); setError('')
    try {
      const fresh = await api<Diary>('memory.diary.get', { memory_id: memoryId })
      if (seq === sequence.current) setDiary(fresh)
    } catch (e) { if (seq === sequence.current) setError(errorMessage(e)) }
    finally { if (seq === sequence.current) setBusy(false) }
  }
  useEffect(() => { void load(); return () => { sequence.current++ } }, [memoryId])
  const pin = async () => {
    if (!diary || busy || inflight.current) return
    const pinned = !diary.pinned
    if (pinAttempt.current?.pinned !== pinned) pinAttempt.current = { pinned, key: operationId('ui-diary-pin') }
    inflight.current = true; setBusy(true); setError('')
    try {
      const result = await api<{ pinned: boolean; pin_summary: PinSummary }>('memory.diary.pin', { memory_id: memoryId, pinned }, pinAttempt.current.key)
      pinAttempt.current = null
      setDiary({ ...diary, pinned: result.pinned, pin_summary: result.pin_summary })
      void onChanged()
    } catch (e) { setError(errorMessage(e)) }
    finally { inflight.current = false; setBusy(false) }
  }
  return <section className="min-h-0 overflow-y-auto p-4 text-[#33405f]">
    {onClose && <button type="button" className={`${button} float-right`} onClick={onClose}>关闭</button>}
    {busy && !diary && <p role="status">正在读取日记…</p>}
    {error && <p role="alert" className="my-2 text-sm text-[#a8622c]">{error}</p>}
    {!diary && !busy && <button className={button} onClick={() => void load()}>重试读取</button>}
    {diary && (editing ? <DiaryEditor diary={diary} onCancel={() => setEditing(false)} onSaved={saved => { setDiary(saved); setEditing(false); void onChanged() }} /> : <>
      <h2 className="serif mt-2 text-xl font-bold text-[#1f3a68]">{diary.original_title}</h2>
      <p className="my-2 text-xs text-[#8a7a52]">{AUTHORS[diary.author] || diary.author} · 写于 {diary.written_date}{diary.updated_at !== diary.created_at ? ' · 已编辑' : ''}</p>
      <p className="whitespace-pre-wrap break-words text-[15px] leading-loose">{diary.text}</p>
      {!!diary.our_words?.length && <div className="mt-4 space-y-2 rounded-lg bg-[#fbf6e8] p-3"><h3 className="text-sm text-[#a8862c]">我们的话</h3>{diary.our_words.map((word, i) => <p key={word.word_id || i} className="whitespace-pre-wrap text-sm"><strong>{AUTHORS[word.speaker]}：</strong>{word.text}</p>)}</div>}
      <div className="my-4 flex flex-wrap gap-2">
        <button className={button} disabled={busy} onClick={() => setEditing(true)}>编辑日记</button>
        <button className={button} disabled={busy} aria-pressed={diary.pinned} onClick={() => void pin()}>{diary.pinned ? '取消 pin' : 'pin 到开窗包'}</button>
      </div>
      <PinCount summary={diary.pin_summary} />
      <p className="mt-2 text-xs text-[#8a7a52]">日记不参与记忆召回。可以编辑，不能删除；已 pin 的日记会带入下一次开窗包。</p>
    </>)}
  </section>
}

export default function DiaryNotebook({ onChanged }: { onChanged: () => void | Promise<void> }) {
  const [author, setAuthor] = useState('')
  const [pinnedOnly, setPinnedOnly] = useState(false)
  const [items, setItems] = useState<Diary[]>([])
  const [cursor, setCursor] = useState<Record<string, string> | null>(null)
  const [summary, setSummary] = useState<PinSummary>()
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const [writing, setWriting] = useState(false)
  const [openId, setOpenId] = useState<string | null>(null)
  const sequence = useRef(0)
  const load = async (append = false) => {
    const seq = ++sequence.current
    setBusy(true); setError('')
    try {
      const page = await api<DiaryPage>('memory.diary.list', { limit: 50, ...(author ? { author } : {}), ...(pinnedOnly ? { pinned: true } : {}), ...(append && cursor ? { cursor } : {}) })
      if (seq !== sequence.current) return
      setItems(previous => append ? [...previous, ...page.items] : page.items)
      setCursor(page.next_cursor || null); setSummary(page.pin_summary)
    } catch (e) { if (seq === sequence.current) setError(errorMessage(e)) }
    finally { if (seq === sequence.current) setBusy(false) }
  }
  useEffect(() => { setItems([]); setCursor(null); void load(); return () => { sequence.current++ } }, [author, pinnedOnly])
  const changed = () => { void load(); void onChanged() }
  return <section className="space-y-4 pb-4">
    <div className="flex flex-wrap items-center justify-between gap-3"><h2 className="serif text-xl font-bold text-[#1f3a68]">我们的日记</h2><button className={button} onClick={() => setWriting(true)}>写今天的日记</button></div>
    <p className="text-sm text-[#8a7a52]">两个人都可以写、编辑和选择开窗日记。日记不参与召回，写入日期不可补档，正文可以修改，日记不能删除。</p>
    <PinCount summary={summary} />
    {writing && <DiaryEditor onCancel={() => setWriting(false)} onSaved={() => { setWriting(false); changed() }} />}
    <div className="flex flex-wrap gap-2">
      {[['', '全部日记'], ['qiaosheng', '宿主用户的日记'], ['jiaming', 'char的日记']].map(([value, label]) => <button key={value} className={`${button} ${author === value ? 'bg-[#f3e6c2]' : ''}`} aria-pressed={author === value} onClick={() => setAuthor(value)}>{label}</button>)}
      <button className={`${button} ${pinnedOnly ? 'bg-[#f3e6c2]' : ''}`} aria-pressed={pinnedOnly} onClick={() => setPinnedOnly(value => !value)}>只看已 pin</button>
      <button className={button} disabled={busy} onClick={() => void load()}>刷新</button>
    </div>
    {error && <p role="alert" className="text-sm text-[#a8622c]">{error}</p>}
    {busy && <p role="status" className="text-sm text-[#8a7a52]">正在读取…</p>}
    {!busy && !items.length && !error && <p className="py-6 text-center text-sm text-[#8a7a52]">这里还没有日记。</p>}
    {items.map(item => <article key={item.memory_id} className="border-t border-[#e6dcc3] pt-3">
      <button className="w-full text-left" onClick={() => setOpenId(openId === item.memory_id ? null : item.memory_id)} aria-expanded={openId === item.memory_id}>
        <strong className="serif text-[#1f3a68]">{item.original_title}</strong>
        <span className="ml-2 text-xs text-[#a8862c]">{AUTHORS[item.author] || item.author} · {item.written_date}{item.pinned ? ' · 已 pin' : ''}</span>
        <p className="mt-1 line-clamp-3 text-sm text-[#4a5675]">{item.excerpt || item.text}</p>
      </button>
      {openId === item.memory_id && <DiaryDetail memoryId={item.memory_id} onChanged={changed} />}
    </article>)}
    {cursor && <button className={button} disabled={busy} onClick={() => void load(true)}>加载更多日记</button>}
  </section>
}
