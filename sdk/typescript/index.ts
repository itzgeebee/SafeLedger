/** Node HTTP client. One instance per trusted origin, tenant and credential. */
export type Payment = {
  source_account_id: string
  destination_account_id: string
  currency: string
  amount: string
  reference?: string
}
export type Receipt = Payment & {transaction_id: string, fee_amount: string, status: string}
export type Hold = Payment & {id: string, captured_amount: string, remaining_amount: string, status: string}
export type Balance = {book_balance: string, held_balance: string, available_balance: string}
export type Category = "authorization" | "validation" | "conflict" | "rate_limit" |
  "unknown_outcome" | "transport" | "http"

export class LedgerError extends Error {
  constructor(readonly category: Category, readonly status?: number, readonly requestId?: string | null) {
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
    if (key !== undefined && (!key.trim() || key.trim() !== key))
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
        const category = s === 401 || s === 403 ? "authorization" :
          s === 409 ? "conflict" : s === 400 || s === 422 ? "validation" :
          s === 429 ? "rate_limit" : s === 408 || s >= 500 ? "unknown_outcome" : "http"
        throw new LedgerError(category, s, response.headers.get("x-request-id"))
      }
      const value = await response.json()
      if (method === "POST" && (!value[path === "transfers" ? "transaction_id" : "id"] ||
          typeof value.amount !== "string")) throw new Error("Incomplete receipt")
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

  transfer(payment: Payment & {fee_amount?: string}, key: string) {
    return this.request<Receipt>("transfers","POST",
      {...payment, amount: money(payment.amount), fee_amount: money(payment.fee_amount ?? "0.00")}, key)
  }
  balance(account: string) {
    return this.request<Balance>("accounts/" + id(account) + "/balance","GET")
  }
  reserve(payment: Payment & {expires_at?: string}, key: string) {
    return this.request<Hold>("holds","POST",{...payment, amount: money(payment.amount)},key)
  }
  capture(hold: string, amount: string, key: string) {
    return this.request<Hold>("holds/" + id(hold) + "/capture","POST",{amount: money(amount)},key)
  }
  release(hold: string) {
    return this.request<Hold>("holds/" + id(hold) + "/release","POST")
  }
}
