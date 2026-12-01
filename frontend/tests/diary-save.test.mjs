import assert from 'node:assert/strict'
import test from 'node:test'
import { ApiError, diarySaveRejected } from '../src/api.ts'

test('首次明确拒绝可改草稿，确认期间只有该操作键的回滚证明能解锁', () => {
  for (const code of ['BODY_TOO_LARGE', 'RATE_LIMITED', 'FORBIDDEN', 'CONFLICT', 'DIARY_AUTHOR_UNKNOWN', 'DIARY_PIN_LIMIT']) {
    const refusedRequest = new ApiError(code, code, {}, 409)
    assert.equal(diarySaveRejected(refusedRequest, false), true)
    assert.equal(diarySaveRejected(refusedRequest, true), false)
  }
  const rollback = new ApiError('VERSION_CONFLICT', '版本冲突', { diary_operation_status: 'not_committed' }, 409)
  assert.equal(diarySaveRejected(rollback, true), true)
  assert.equal(diarySaveRejected(new TypeError('lost response'), false), false)
  for (const err of [
    new ApiError('OUTCOME_UNKNOWN', '待核实', {}, 409),
    new ApiError('IDEMPOTENCY_IN_PROGRESS', '执行中', {}, 409),
    new ApiError('SESSION_CHANGED', '登录变更'),
    new ApiError('INTERNAL', '服务异常', {}, 500),
    new ApiError('503', '网关不可用'),
  ]) {
    assert.equal(diarySaveRejected(err, false), false)
    assert.equal(diarySaveRejected(err, true), false)
  }
})
