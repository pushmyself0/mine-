// GET /api/bed-quote?q=AAPL | 005930 | 삼성전자
// Fetches Yahoo Finance fundamentals for BED form autofill.

const YAHOO_HEADERS = {
  'User-Agent': 'Mozilla/5.0 (compatible; AlohaBED/1.0)',
  Accept: 'application/json',
};

function num(v) {
  const n = Number(v);
  return Number.isFinite(n) ? n : null;
}

function pick(obj, path) {
  let cur = obj;
  for (const key of path.split('.')) {
    if (!cur || typeof cur !== 'object') return null;
    cur = cur[key];
  }
  if (cur && typeof cur === 'object' && 'raw' in cur) return cur.raw;
  return cur;
}

async function yahooJson(url) {
  const res = await fetch(url, { headers: YAHOO_HEADERS });
  if (!res.ok) throw new Error('yahoo http ' + res.status);
  return res.json();
}

async function searchSymbol(q) {
  const url = 'https://query1.finance.yahoo.com/v1/finance/search?q=' + encodeURIComponent(q) + '&quotesCount=8&newsCount=0';
  const j = await yahooJson(url);
  const quotes = Array.isArray(j.quotes) ? j.quotes : [];
  const prefer = quotes.find((x) => x.quoteType === 'EQUITY' && (/\.KS$|\.KQ$/i.test(x.symbol) || !/\./.test(x.symbol)));
  return prefer || quotes.find((x) => x.quoteType === 'EQUITY') || quotes[0] || null;
}

function normalizeQuery(raw) {
  const q = String(raw || '').trim();
  if (!q) return '';
  if (/^\d{6}$/.test(q)) return q + '.KS';
  if (/^\d{6}\.(KS|KQ)$/i.test(q)) return q.toUpperCase();
  return q;
}

async function resolveSymbol(raw) {
  const q = normalizeQuery(raw);
  if (!q) return null;
  if (/^[A-Za-z][A-Za-z0-9.-]{0,15}$/.test(q) || /\.(KS|KQ)$/i.test(q)) {
    return { symbol: q.toUpperCase(), name: '' };
  }
  const hit = await searchSymbol(q);
  if (!hit || !hit.symbol) return null;
  return { symbol: hit.symbol, name: hit.shortname || hit.longname || '' };
}

async function quoteSummary(symbol) {
  const modules = [
    'price',
    'summaryDetail',
    'defaultKeyStatistics',
    'financialData',
    'balanceSheetHistory',
    'incomeStatementHistory',
  ].join(',');
  const url =
    'https://query2.finance.yahoo.com/v10/finance/quoteSummary/' +
    encodeURIComponent(symbol) +
    '?modules=' +
    modules;
  return yahooJson(url);
}

function fromStatements(result, shares) {
  let bps = null;
  let eps = null;
  try {
    const bs = result.balanceSheetHistory && result.balanceSheetHistory.balanceSheetStatements;
    const row = Array.isArray(bs) && bs[0];
    if (row && shares) {
      const equity =
        num(pick(row, 'totalStockholderEquity')) ||
        num(pick(row, 'stockholdersEquity')) ||
        num(pick(row, 'commonStockEquity'));
      if (equity != null) bps = equity / shares;
    }
  } catch (_) {}
  try {
    const inc = result.incomeStatementHistory && result.incomeStatementHistory.incomeStatementHistory;
    const row = Array.isArray(inc) && inc[0];
    if (row && shares) {
      const ni = num(pick(row, 'netIncome')) || num(pick(row, 'netIncomeApplicableToCommonShares'));
      if (ni != null) eps = ni / shares;
    }
  } catch (_) {}
  return { bps, eps };
}

function buildPayload(symbol, hintName, result) {
  const priceMod = result.price || {};
  const stats = result.defaultKeyStatistics || {};
  const fin = result.financialData || {};
  const sum = result.summaryDetail || {};

  let price =
    num(pick(priceMod, 'regularMarketPrice')) ||
    num(pick(priceMod, 'postMarketPrice')) ||
    num(pick(sum, 'regularMarketPrice'));
  let bps = num(pick(stats, 'bookValue'));
  let eps = num(pick(stats, 'trailingEps')) || num(pick(fin, 'trailingEps'));
  let dps = num(pick(sum, 'dividendRate'));
  if (dps == null) dps = 0;
  let roeRaw = num(pick(fin, 'returnOnEquity'));
  let roe = roeRaw == null ? null : Math.abs(roeRaw) <= 2 ? roeRaw * 100 : roeRaw;
  const shares = num(pick(stats, 'sharesOutstanding')) || num(pick(priceMod, 'sharesOutstanding'));
  const derived = fromStatements(result, shares);
  if (bps == null) bps = derived.bps;
  if (eps == null) eps = derived.eps;
  if (roe == null && bps && eps && bps !== 0) roe = (eps / bps) * 100;

  const name =
    hintName ||
    pick(priceMod, 'shortName') ||
    pick(priceMod, 'longName') ||
    symbol;
  const currency = pick(priceMod, 'currency') || pick(sum, 'currency') || null;

  const missing = ['price', 'bps', 'eps', 'roe'].filter((k) => ({ price, bps, eps, roe }[k] == null));
  const unsuitable = eps != null && roe != null && bps != null && (eps < 0 || roe < 0 || bps <= 0);

  return {
    ok: missing.length === 0 && !unsuitable,
    symbol,
    name: String(name || symbol),
    currency,
    price: price == null ? null : Math.round(price * 10000) / 10000,
    bps: bps == null ? null : Math.round(bps * 10000) / 10000,
    eps: eps == null ? null : Math.round(eps * 10000) / 10000,
    dps: dps == null ? null : Math.round(dps * 10000) / 10000,
    roe: roe == null ? null : Math.round(roe * 10000) / 10000,
    req: 8,
    error: missing.length
      ? 'missing: ' + missing.join(', ')
      : unsuitable
        ? 'EPS/ROE/BPS not suitable for BED'
        : null,
  };
}

module.exports = async function handler(req, res) {
  res.setHeader('Access-Control-Allow-Origin', '*');
  res.setHeader('Access-Control-Allow-Methods', 'GET, OPTIONS');
  if (req.method === 'OPTIONS') {
    res.status(204).end();
    return;
  }
  if (req.method !== 'GET') {
    res.status(405).json({ ok: false, error: 'GET only' });
    return;
  }

  try {
    const q = (req.query && (req.query.q || req.query.symbol || req.query.ticker)) || '';
    const resolved = await resolveSymbol(q);
    if (!resolved) {
      res.status(404).json({ ok: false, error: '종목을 찾지 못했어요.' });
      return;
    }
    const summary = await quoteSummary(resolved.symbol);
    const result =
      summary &&
      summary.quoteSummary &&
      Array.isArray(summary.quoteSummary.result) &&
      summary.quoteSummary.result[0];
    if (!result) {
      res.status(502).json({ ok: false, error: 'Yahoo 응답이 비어 있어요.', symbol: resolved.symbol });
      return;
    }
    const payload = buildPayload(resolved.symbol, resolved.name, result);
    res.status(200).json(payload);
  } catch (err) {
    res.status(500).json({ ok: false, error: String((err && err.message) || err || 'fetch failed') });
  }
};
