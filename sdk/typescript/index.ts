/** Node HTTP client. One instance per trusted origin, tenant and credential. */
export type Payment = {
  source_account_id: string
  destination_account_id: string
  currency: string
  amount: string
  reference?: string
}
export type Receipt = Payment & {transaction_id: string, fee_amount: string, status: "SUCCESS", created_at: string}
export type Hold = Payment & {id: string, transaction_id: string | null, captured_amount: string, remaining_amount: string, status: string}
export type Balance = {book_balance: string, held_balance: string, available_balance: string}
export type Category = "authorization" | "validation" | "conflict" | "rate_limit" |
  "unknown_outcome" | "transport" | "http" | "funds"

export class LedgerError extends Error {
  constructor(readonly category: Category, readonly status?: number, readonly requestId?: string | null, readonly code?: string | null) {
    super("SafeLedger " + category)
  }
}

export function money(value: string): string {
  if (typeof value !== "string" || !/^[0-9]{1,16}(?:\.[0-9]{1,2})?$/.test(value))
    throw new LedgerError("validation")
  return value
}

function id(value: string) {
  if (!/^[a-f0-9]{8}-(?:[a-f0-9]{4}-){3}[a-f0-9]{12}$/i.test(value))
    throw new LedgerError("validation")
  return value
}

function minor(value: string): bigint {
  const [units,fraction = ""] = money(value).split(".")
  return BigInt(units + fraction.padEnd(2,"0"))
}

function validateReceipt(path: string, data: Record<string,string>, body: object) {
  const terms = body as Record<string,string>
  function check(condition: boolean) {
    if (!condition) throw new Error("Invalid receipt")
  }
  for (const field of ["source_account_id","destination_account_id"]) {
    check(typeof data[field] === "string")
    id(data[field])
    if (field in terms) check(data[field].toLowerCase() === terms[field].toLowerCase())
  }
  check(typeof data.currency === "string" && data.currency.length === 3)
  if ("currency" in terms) check(data.currency === terms.currency)
  check(typeof data.created_at === "string" && /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)$/.test(data.created_at)
        && Number.isFinite(Date.parse(data.created_at)))
  const total = minor(data.amount)
  check(total > 0n)
  if ("amount" in terms && !path.endsWith("/capture")) check(total === minor(terms.amount))
  if (path === "transfers" || path === "transfers/receipt") {
    check(typeof data.transaction_id === "string")
    id(data.transaction_id)
    check(data.status === "SUCCESS")
    const fee = minor(data.fee_amount)
    if ("fee_amount" in terms) check(fee === minor(terms.fee_amount))
    return
  }
  id(data.id)
  if (path.startsWith("holds/") && path !== "holds/receipt") check(data.id.toLowerCase() === path.split("/")[1].toLowerCase())
  check(["reserved","released","expired","captured"].includes(data.status))
  const captured = minor(data.captured_amount)
  check((data.status === "captured" ? captured === total : captured < total) && minor(data.remaining_amount) === (data.status === "reserved" ? total-captured : 0n))
  if (path.endsWith("/capture/receipt")) {
    check(["captured","reserved"].includes(data.status) && captured > 0n && typeof data.transaction_id === "string")
    id(data.transaction_id)
  }
  if (path.endsWith("/capture")) check(["captured","reserved"].includes(data.status) && captured >= minor(terms.amount))
  if (path.endsWith("/release")) check(data.status === "released")
}

export class Client {
  readonly #base: string
  readonly #headers: Record<string,string>

  constructor(origin: string, key: string, tenant = "default") {
    const url = new URL(origin)
    if (url.pathname !== "/" || url.username || url.password || url.search || url.hash ||
        (url.protocol !== "https:" && !(url.protocol === "http:" &&
          ["localhost","127.0.0.1","[::1]"].includes(url.hostname))) || !key.startsWith("sl_"))
      throw new LedgerError("validation")
    this.#base = url.origin + "/api/v1/"
    this.#headers = {Authorization: "Bearer " + key, "X-Tenant-ID": tenant}
  }

  private async request<T>(path: string, method: "GET"|"POST", body?: object, key?: string): Promise<T> {
    if (key !== undefined && (!key.trim() || key.trim() !== key || !/^[ -~]{1,128}$/.test(key)))
      throw new LedgerError("validation")
    const headers = {...this.#headers, "Content-Type":"application/json",
      ...(key ? {"Idempotency-Key":key} : {})}
    try {
      const response = await fetch(this.#base + path, {
        method, headers, body: JSON.stringify(body), redirect: "error",
        signal: AbortSignal.timeout(15000)
      })
      if (!response.ok) {
        const s = response.status
        const code = response.headers.get("x-safeledger-error")
        const category = code === "INSUFFICIENT_FUNDS" ? "funds" : s === 401 || s === 403 ? "authorization" :
          s === 409 ? "conflict" : s === 400 || s === 422 ? "validation" :
          s === 429 ? "rate_limit" : s === 408 || s >= 500 ? "unknown_outcome" : "http"
        throw new LedgerError(category, s, response.headers.get("x-request-id"), code)
      }
      const value = await response.json()
      if (method === "POST" || path === "transfers/receipt" || path.startsWith("holds/")) {
        try {
          validateReceipt(path,value,body ?? {})
        } catch {
          throw new LedgerError("unknown_outcome",response.status,response.headers.get("x-request-id"))
        }
      }
      for (const field of ["amount","fee_amount","captured_amount","remaining_amount",
                           "balance","book_balance","available_balance","held_balance"]) {
        if (field in value && typeof value[field] !== "string") throw new Error("Invalid monetary response")
      }
      return value as T
    } catch (error) {
      if (error instanceof LedgerError) throw error
      throw new LedgerError(method === "POST" ? "unknown_outcome" : "transport")
    }
  }

  async transfer(payment: Payment & {fee_amount?: string}, key: string) {
    if (!/^[A-Z]{3}$/.test(payment.currency) || minor(payment.amount)+minor(payment.fee_amount ?? "0") >= 10n**18n)
      throw new LedgerError("validation")
    return this.request<Receipt>("transfers","POST",
      {...payment, amount: money(payment.amount), fee_amount: money(payment.fee_amount ?? "0.00")}, key)
  }
  receipt(key: string) {
    return this.request<Receipt>("transfers/receipt","GET",undefined,key)
  }
  balance(account: string) {
    return this.request<Balance>("accounts/" + id(account) + "/balance","GET")
  }
  async reserve(payment: Payment & {expires_at?: string}, key: string) {
    if (!/^[A-Z]{3}$/.test(payment.currency)) throw new LedgerError("validation")
    return this.request<Hold>("holds","POST",{...payment, amount: money(payment.amount)},key)
  }
  holdReceipt(key: string) {
    return this.request<Hold>("holds/receipt","GET",undefined,key)
  }
  captureReceipt(hold: string, key: string) {
    return this.request<Hold>("holds/" + id(hold) + "/capture/receipt","GET",undefined,key)
  }
  hold(hold: string) {
    return this.request<Hold>("holds/" + id(hold),"GET")
  }
  capture(hold: string, amount: string, key: string) {
    return this.request<Hold>("holds/" + id(hold) + "/capture","POST",{amount: money(amount)},key)
  }
  release(hold: string) {
    return this.request<Hold>("holds/" + id(hold) + "/release","POST")
  }
}

/** Exact, portable v1 terms. The caller must independently bind actor and tenant. */
export type TransferRecord = {
  version: 1
  tenant: string
  actor: string
  key: string
  source: string
  destination: string
  currency: string
  amount_minor: string
  fee_minor: string
  reference: string | null
}

export function parseTransfer(value: unknown): TransferRecord {
  if (!value || typeof value !== "object" || Array.isArray(value)) throw new LedgerError("validation")
  const v = value as Record<string, unknown>
  const fields = ["version","tenant","actor","key","source","destination","currency","amount_minor","fee_minor","reference"]
  if (Object.keys(v).length !== fields.length || fields.some(k => !Object.hasOwn(v,k)))
    throw new LedgerError("validation")
  function matches(key: string, pattern: RegExp): string {
    const s = v[key]
    if (typeof s !== "string" || !pattern.test(s)) throw new LedgerError("validation")
    return s
  }
  for (const k of ["actor","source","destination"])
    matches(k,/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/)
  matches("tenant",/^[a-z][a-z0-9_-]{0,47}$/)
  matches("currency",/^[A-Z]{3}$/)
  const key = matches("key",/^[ -~]{1,128}$/)
  const amount = matches("amount_minor",/^[1-9][0-9]{0,17}$/)
  const fee = matches("fee_minor",/^(?:0|[1-9][0-9]{0,17})$/)
  if (v.version !== 1 || v.source === v.destination || key !== key.trim() ||
      BigInt(amount) + BigInt(fee) >= 10n ** 18n ||
      (v.reference !== null && (typeof v.reference !== "string" || [...v.reference].length > 128)))
    throw new LedgerError("validation")
  return value as TransferRecord
}
