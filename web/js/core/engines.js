import { state } from '../lib/state.js';

const ENGINE_ORDER = ['cohere', 'parakeet', 'whisper-batch', 'qwen3', 'cohere-stream', 'nemotron-stream', 'parakeet-stream', 'whisper', 'nano'];

export function engById(id) {
  return state.engineInfo && state.engineInfo.engines.filter(function (e) { return e.id === id; })[0];
}

const modelPicks = new Map();

export function rememberModel(engine, model) {
  if (engine && model) modelPicks.set(engine, model);
}

export function preferredModel(e) {
  var picked = modelPicks.get(e.id);
  if (picked && e.models.includes(picked)) return picked;
  var saved = state.engineInfo.engine_models && state.engineInfo.engine_models[e.id];
  return saved && e.models.includes(saved) ? saved : '';
}

export function sharedModelPair(tr) {
  return tr.you.engine === tr.them.engine && ['whisper-batch', 'cohere'].includes(tr.you.engine);
}

export function dualModelChecks(tr) {
  return sharedModelPair(tr) ? [tr.you] : [tr.you, tr.them];
}

export function engRank(id) {
  var i = ENGINE_ORDER.indexOf(id);
  return i < 0 ? ENGINE_ORDER.length : i;
}

export function engName(id) {
  var e = engById(id);
  return e ? e.name : (id || '-');
}

export function engShort(id) { return engName(id).replace(/\s*\([^)]*\)\s*$/, '').trim(); }
