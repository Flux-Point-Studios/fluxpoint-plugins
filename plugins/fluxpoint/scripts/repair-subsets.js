// Embedded only for opted-in integration reviewers. Observations are relayed by
// the reviewer. Consistency with the pinned context grants no acceptance credit.
function repairSubsetReceipt(evidence, context) {
  const unresolved = {status: 'unresolved', assurance: 'reviewer-reported',
    reason: 'Missing or inconsistent subset evidence from the independent reviewer.'}
  const receipt = evidence.subsetDiagnosis
  if (!receipt || receipt.base !== context.base || receipt.maxAttempts !== context.subsetAttempts ||
      !Array.isArray(receipt.attempts) || receipt.attempts.length > context.subsetAttempts ||
      !Array.isArray(receipt.members)) return unresolved
  const sha256 = value => typeof value === 'string' && /^[0-9a-f]{64}$/.test(value)
  const treeId = value => typeof value === 'string' && /^[0-9a-f]+$/.test(value) && value.length === context.base.length
  if (!sha256(context.integrated.patchSha256) || receipt.integratedPatchSha256 !== context.integrated.patchSha256 ||
      evidence.integrated.patchSha256 !== context.integrated.patchSha256) return unresolved

  const exitMatches = (s, n) => typeof s === 'string' && (s === 'exit ' + n || s.startsWith('exit ' + n + ':'))
  for (const obs of [evidence.base, ...evidence.rounds, evidence.integrated]) {
    if (!exitMatches(obs.controlResult, 0) || !exitMatches(obs.result, obs.reproduces ? 1 : 0)) return unresolved
  }
  const latest = new Map()
  const versions = new Set()
  for (const row of context.patches) {
    const version = JSON.stringify([row.item, row.round])
    if (versions.has(version)) return unresolved
    versions.add(version)
    if (!latest.has(row.item) || latest.get(row.item).round < row.round) latest.set(row.item, row)
  }
  const keys = [...latest.keys()]
  if (receipt.members.length !== keys.length) return unresolved
  const observations = new Map([[JSON.stringify([]), evidence.base.reproduces]])
  const members = []
  for (const [index, row] of [...latest.values()].entries()) {
    const member = receipt.members[index]
    const seen = evidence.rounds.find(r => repairPatchKey(r) === repairPatchKey(row))
    if (!member || member.item !== row.item || member.round !== row.round || !sha256(row.patchSha256) ||
        member.patchSha256 !== row.patchSha256 || !seen || seen.patchSha256 !== row.patchSha256) return unresolved
    observations.set(JSON.stringify([row.item]), seen.reproduces)
    members.push({item: row.item, round: row.round, patchSha256: row.patchSha256})
  }
  const result = {base: context.base, maxAttempts: context.subsetAttempts, members, attempts: [],
    integratedPatchSha256: context.integrated.patchSha256, assurance: 'reviewer-reported'}
  for (const field of ['composedTree', 'integratedTree']) {
    if (receipt[field] !== undefined) {
      if (!treeId(receipt[field])) return unresolved
      result[field] = receipt[field]
    }
  }
  const boundedText = s => typeof s === 'string' && s.length > 0 && s.length <= 1000
  if (evidence.base.reproduces || !result.integratedTree || result.composedTree !== result.integratedTree ||
      keys.length === 1 && !observations.get(JSON.stringify(keys))) {
    if (receipt.status !== 'unresolved' || receipt.attempts.length || receipt.reproducingMembers !== undefined) return unresolved
    return {...result, status: 'unresolved', reason: boundedText(receipt.reason) ? receipt.reason : unresolved.reason}
  }
  observations.set(JSON.stringify(keys), true)
  const isSubset = ids => Array.isArray(ids) && ids.length > 0 && ids.length <= keys.length &&
    ids.every((id, i) => latest.has(id) && (i === 0 || keys.indexOf(ids[i - 1]) < keys.indexOf(id)))
  const firstExit = (text, code) => boundedText(text) && exitMatches(text, code)
  const treeResults = new Map([[result.integratedTree, true]])
  for (const row of receipt.attempts) {
    if (!row || !isSubset(row.members)) return unresolved
    const key = JSON.stringify(row.members)
    if (observations.has(key)) return unresolved
    if (row.status === 'inconclusive' && boundedText(row.reason)) {
      if (row.tree !== undefined && !treeId(row.tree)) return unresolved
      const attempt = {members: row.members, status: row.status, reason: row.reason}
      if (row.tree !== undefined) attempt.tree = row.tree
      result.attempts.push(attempt)
      observations.set(key, null)
      continue
    }
    const reproduced = row.status === 'reproduced'
    if (!reproduced && row.status !== 'defended' || !treeId(row.tree) || !firstExit(row.controlResult, 0) ||
        !firstExit(row.result, reproduced ? 1 : 0) || treeResults.has(row.tree) && treeResults.get(row.tree) !== reproduced) return unresolved
    result.attempts.push({members: row.members, tree: row.tree, status: row.status, result: row.result, controlResult: row.controlResult})
    observations.set(key, reproduced)
    treeResults.set(row.tree, reproduced)
  }
  const candidate = receipt.reproducingMembers
  if (!isSubset(candidate) || observations.get(JSON.stringify(candidate)) !== true) return unresolved
  const minimal = candidate.every(id => observations.get(JSON.stringify(candidate.filter(k => k !== id))) === false)
  const status = minimal ? (candidate.length === 1 ? 'single-slice' : 'interaction') : 'unresolved'
  if (status !== receipt.status || minimal !== receipt.oneMinimal) return unresolved
  return {...result, status, oneMinimal: minimal, reproducingMembers: candidate,
    ...(status === 'unresolved' && boundedText(receipt.reason) ? {reason: receipt.reason} : {})}
}

function repairReviewedSubsets(check, context) {
  return {...check, findings: check.findings.map(f => {
    const evidence = {...f.originEvidence}
    if (f.origin === 'spec-text') delete evidence.subsetDiagnosis
    else evidence.subsetDiagnosis = repairSubsetReceipt(evidence, context)
    return {...f, originEvidence: evidence}
  })}
}
