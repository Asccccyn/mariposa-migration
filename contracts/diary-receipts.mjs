import contract from './diary-receipts.json' with { type: 'json' }

// Only the structural keywords used by this versioned diary contract are needed
// in the unbundled web client. Request-dependent checks live below.
function matches(schema, value) {
  if (schema.$ref) return matches(contract.$defs[schema.$ref.slice('#/$defs/'.length)], value)
  if (schema.anyOf) return schema.anyOf.some(option => matches(option, value))
  if ('const' in schema) return value === schema.const
  if (schema.enum) return schema.enum.includes(value)
  switch (schema.type) {
    case 'object':
      return value !== null && typeof value === 'object' && !Array.isArray(value)
        && schema.required.every(key => Object.hasOwn(value, key) && matches(schema.properties[key], value[key]))
    case 'integer': return Number.isSafeInteger(value) && value >= schema.minimum
    case 'string': return typeof value === 'string' && value.length >= (schema.minLength ?? 0)
    case 'boolean': return typeof value === 'boolean'
    case 'null': return value === null
    default: return false
  }
}

function storedText(value) {
  // Python str.strip() uses Unicode White_Space plus the four information separators.
  return typeof value === 'string'
    ? value.replace(/^[\p{White_Space}\u001c-\u001f]+|[\p{White_Space}\u001c-\u001f]+$/gu, '')
    : undefined
}

export function validDiaryReceipt(action, args, actor, result, target) {
  const schema = contract.actions[action]
  if (!schema || !matches(schema, result) || !['qiaosheng', 'jiaming'].includes(actor)) return false
  const targetId = args.memory_id ?? target?.memory_id
  if (targetId && result.memory_id !== targetId) return false
  if (action === 'create' || action === 'update') {
    return result.author === actor && result.version === (action === 'create' ? 1 : args.expected_version + 1)
      && (!args.original_title || result.original_title === storedText(args.original_title))
  }
  if (action === 'pin') return result.pinned === args.pinned
  if (result.status === 'deleted') return action === 'delete' && result.author === actor
    && (!target?.author || target.author === actor)
  const request = result.request
  const status = result.status === 'pending_approval' ? 'pending' : result.status
  if (request.status !== status || request.request_id !== result.request_id || request.memory_id !== result.memory_id
      || request.requester_principal === request.approver_principal || (args.request_id && result.request_id !== args.request_id)
      || (status === 'approved' && !result.deleted) || (status === 'pending' && result.deleted)) return false
  if (action === 'delete') return request.requester_principal === actor && request.reason === storedText(args.reason)
  if (action === 'delete.withdraw') return status === 'withdrawn' && request.requester_principal === actor
  return action === 'delete.decide' && request.approver_principal === actor
    && status === (args.decision === 'approve' ? 'approved' : 'rejected')
}
