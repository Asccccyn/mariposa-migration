import assert from 'node:assert/strict'
import test from 'node:test'
import { api, ApiError } from '../src/api.ts'
import { diaryFieldPatch, rebaseDiaryFields, createDiaryOperations, diaryWordsPatch, diaryWriteRejected, storedDiaryWords } from '../../contracts/diary-operations.mjs'
import { validDiaryReceipt } from '../../contracts/diary-receipts.mjs'

test('标题和申请理由以 Mari 存储的 Unicode 空白规则核对', () => {
  const actor = 'qiaosheng'
  for (const [input, stored] of [['\u0085标题\u001f', '标题'], ['\ufeff标题\ufeff', '\ufeff标题\ufeff']]) {
    const entry = { memory_id:'d1', version:1, author:actor, written_date:'2026-12-01', original_title:stored, text:'正文' }
    assert.ok(validDiaryReceipt('create', {original_title:input}, actor, entry))
    assert.equal(validDiaryReceipt('create', {original_title:'另一个标题'}, actor, entry), false)
    const request = { memory_id:'d1', request_id:'r1', status:'pending', requester_principal:actor, approver_principal:'jiaming', reason:stored }
    const receipt = { memory_id:'d1', request_id:'r1', status:'pending_approval', deleted:false, request }
    assert.ok(validDiaryReceipt('delete', {memory_id:'d1',reason:input}, actor, receipt))
  }
})

test('只有基于可核实话语的修改才替换整组', () => {
  const word = { word_id:'w1', speaker:'jiaming', text:'原话' }
  for (const source of [undefined, [{speaker:'jiaming',text:'缺少身份'}], [word, word]]) {
    assert.deepEqual(diaryWordsPatch(storedDiaryWords(source), []), {})
  }
  const original = storedDiaryWords([word])
  assert.deepEqual(diaryWordsPatch(original, [{...word}]), {})
  assert.deepEqual(diaryWordsPatch(original, []), {our_words:[]})
})

test('首次明确拒绝可改草稿，确认期间只有该操作键的回滚证明能解锁', () => {
  for (const code of ['BODY_TOO_LARGE', 'RATE_LIMITED', 'FORBIDDEN', 'CONFLICT', 'DIARY_AUTHOR_UNKNOWN', 'DIARY_PIN_LIMIT']) {
    const refusedRequest = new ApiError(code, code, {}, 409)
    assert.equal(diaryWriteRejected(refusedRequest, false), true)
    assert.equal(diaryWriteRejected(refusedRequest, true), false)
  }
  const rollback = new ApiError('VERSION_CONFLICT', '版本冲突', { diary_operation_status: 'not_committed' }, 409)
  assert.equal(diaryWriteRejected(rollback, true), true)
  assert.equal(diaryWriteRejected(new TypeError('lost response'), false), false)
  for (const err of [
    new ApiError('OUTCOME_UNKNOWN', '待核实', {}, 409),
    new ApiError('IDEMPOTENCY_IN_PROGRESS', '执行中', {}, 409),
    new ApiError('SESSION_CHANGED', '登录变更'),
    new ApiError('INTERNAL', '服务异常', {}, 500),
    new ApiError('503', '网关不可用'),
  ]) {
    assert.equal(diaryWriteRejected(err, false), false)
    assert.equal(diaryWriteRejected(err, true), false)
  }
})

test('缺少成功信封的 200 不确认业务写入', async t => {
  t.mock.method(globalThis, 'fetch', async () => Response.json({data:{memory_id:'00001',version:1}}))
  await assert.rejects(api('memory.diary.create',{original_title:'合成',text:'合成正文'},'isolated-key'),
    error => error.code === 'INVALID_CAPABILITY_RESPONSE' && !diaryWriteRejected(error, false))
})

test('待确认内容按身份与原键恢复，已经送出的写入只做小回执查询', async () => {
  let actor = 'qiaosheng', keys = 0, preflights = 0
  const writes = [], lookups = []
  const receipts = new Map()
  const store = createDiaryOperations({
    actor: () => actor,
    newKey: () => 'key-'+(++keys),
    tooLarge: () => { preflights++; return false },
    async write(attempt) {
      writes.push(attempt.key)
      const value = { memory_id:attempt.key, version:1, author:attempt.actor, written_date:'2026-12-01',
        original_title:attempt.args.original_title, text:attempt.args.text }
      receipts.set(attempt.key,value)
      if (attempt.actor === 'qiaosheng') throw new TypeError('synthetic lost reply')
      return value
    },
    async lookup(attempt) { lookups.push(attempt.key); return receipts.get(attempt.key) },
  })
  const first = { action:'create', args:{original_title:'原题',text:'原稿'} }
  await assert.rejects(store.run('create',first))
  first.args.text = '编辑器后来的值'
  actor = 'jiaming'
  assert.equal(store.get('create'),undefined)
  assert.deepEqual(store.entries(),[])
  await store.run('create',{action:'create',args:{original_title:'另一位',text:'另一篇'}})
  actor = 'qiaosheng'
  assert.equal(store.get('create').args.text,'原稿')
  const saved = await store.run('create',first)
  assert.equal(saved.text,'原稿')
  assert.deepEqual(writes,['key-1','key-2'])
  assert.deepEqual(lookups,['key-1'])
  assert.equal(preflights,2)
  assert.deepEqual(store.entries(),[])
})

test('只改标题保留原正文格式，冲突只重放用户改动的字段', () => {
  const entry = {original_title:'旧题',text:'    甲\r\n乙\n\n',mood:'原心情'}
  const draft = {title:'新题',text:'    甲\n乙\n\n',mood:'原心情'}
  assert.deepEqual(diaryFieldPatch(entry,draft),{original_title:'新题'})
  const latest = {...entry,text:'新的正文',mood:'新的心情'}
  const rebased = rebaseDiaryFields(entry,draft,latest)
  assert.deepEqual(rebased,{title:'新题',text:'新的正文',mood:'新的心情'})
  assert.deepEqual(diaryFieldPatch(latest,rebased),{original_title:'新题'})
  assert.deepEqual(diaryFieldPatch(latest,{...rebased,title:'旧题',text:'  乙\n',mood:''}),{text:'  乙\n',mood:null})
})
