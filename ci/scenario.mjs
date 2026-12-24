import assert from "node:assert/strict"
import {readFileSync} from "node:fs"
import {Client, money} from "safeledger-reference"

const scenario = JSON.parse(readFileSync("scenario.json"))
const schema = JSON.parse(readFileSync("v0.2.1.json"))
for (const route of ["/transfers", "/holds", "/holds/{hold_id}/capture", "/holds/{hold_id}/release"])
  assert.ok(schema.paths["/api/v1" + route]?.post, route)
for (const value of scenario.valid) assert.equal(money(value),value)
for (const value of [...scenario.invalid,1.2]) assert.throws(() => money(value),{category:"validation"})
const {ORIGIN, KEY, SRC, DST} = process.env
const client = new Client(ORIGIN, KEY)
const terms = {source_account_id:SRC, destination_account_id:DST, currency:scenario.currency}
const payment = {...terms, amount:scenario.amount, fee_amount:scenario.fee}
const check = async i => assert.equal((await client.balance(SRC)).available_balance,scenario.available[i])
const send = globalThis.fetch
let first
globalThis.fetch = async (...args) => {
  first = await (await send(...args)).json()
  throw new Error("lost response")
}
try {
  await assert.rejects(client.transfer(payment,"order"),{category:"unknown_outcome"})
} finally {
  globalThis.fetch = send
}
const result = await client.transfer(payment,"order")
assert.deepEqual(result,first)
await assert.rejects(client.transfer({...payment,amount:"11"},"order"),{category:"conflict"})
await assert.rejects(new Client(ORIGIN,"sl_invalid").balance(SRC),{category:"authorization"})
await assert.rejects(client.transfer({...payment,currency:"INVALID"},"invalid"),{category:"validation"})
await check(0)
const hold = await client.reserve({...terms,amount:scenario.reserve},"reserve")
await check(1)
const partial = await client.capture(hold.id,scenario.capture,"part")
assert.deepEqual(await client.hold(hold.id),partial)
await check(2)
await client.release(hold.id)
await check(3)
console.log(result.transaction_id)

globalThis.fetch = async () => Response.json({transaction_id:result.transaction_id,amount:"10.00"})
try {
  await assert.rejects(client.transfer(payment,"order"),{category:"unknown_outcome"})
} finally {
  globalThis.fetch = send
}
await assert.rejects(client.transfer({...payment,amount:"200"},"decline"),{code:"INSUFFICIENT_FUNDS",category:"funds"})

assert.deepEqual(await client.receipt("order"), result)
for (const key of scenario.badKeys)
  await assert.rejects(client.transfer(payment,key),{category:"validation"})
await assert.rejects(client.transfer({...terms,amount:scenario.aboveLimit},"limit"),{code:"INVALID_TERMS"})
await assert.rejects(client.transfer({...terms,amount:"1",currency:scenario.wrongCurrency},"mixed"),{code:"CURRENCY_MISMATCH"})
for (const change of scenario.badReceipts) {
  try {
    globalThis.fetch = async () => Response.json({...result,...change})
    await assert.rejects(client.transfer(payment,"order"),{category:"unknown_outcome"})
  } finally { globalThis.fetch = send }
}

const released = await client.hold(hold.id)
assert.equal(released.status, "released")
for (const change of [{id:SRC}, {remaining_amount:"1.00"}, {status:"captured"}]) {
  try {
    globalThis.fetch = async () => Response.json({...released,...change})
    await assert.rejects(client.hold(hold.id),{category:"unknown_outcome"})
  } finally { globalThis.fetch = send }
}
assert.deepEqual(await client.holdReceipt("reserve"),released)
assert.deepEqual(await client.captureReceipt(hold.id,"part"),partial)
for (const change of scenario.invalidPayments)
  await assert.rejects(client.transfer({...payment,...change},"invalid-terms"),{category:"validation"})
