/** Synthetic single-merchant recovery drill. Never submits a provider settlement. */
import assert from "node:assert/strict"
import {createHmac, timingSafeEqual} from "node:crypto"
import {readFileSync} from "node:fs"
import mysql, {RowDataPacket, ResultSetHeader} from "mysql2/promise"
import {Client} from "safeledger-reference"

function env(key: string) {
  const value = process.env[key]
  if (!value) throw new Error("Missing " + key)
  return value
}

const client = new Client(env("ORIGIN"), env("KEY"))
const db = await mysql.createConnection({
  host:"127.0.0.1", port:Number(env("MYSQL_PORT")), user:env("MYSQL_USER"),
  password:env("MYSQL_PASSWORD"), database:env("MYSQL_DATABASE"), decimalNumbers:false
})
// One synthetic order per source wallet. Real merchants assign a unique order UUID.
const order = env("SRC")

async function load() {
  const [rows] = await db.execute<RowDataPacket[]>(
    "SELECT * FROM merchant_orders WHERE id=?", [order])
  assert.equal(rows.length,1)
  return rows[0]
}

async function submit() {
  const row = await load()
  assert.equal(row.state,"pending")
  return client.transfer({source_account_id:row.src,destination_account_id:row.dst,
    currency:row.currency,amount:row.amount,reference:row.id},row.id)
}

type Delivery = {body:string,headers:Record<string,string>}

async function receive({body,headers}:Delivery) {
  const ts = headers["x-safeledger-timestamp"]
  assert.match(ts,/^[0-9]+$/)
  assert.ok(Math.abs(Date.now()/1000 - Number(ts)) <= 300)
  const digest = createHmac("sha256",env("WEBHOOK_SECRET")).update(ts+"."+body).digest()
  const signature = Buffer.from(headers["x-safeledger-signature"],"hex")
  assert.ok(signature.length === digest.length && timingSafeEqual(signature,digest))
  const event = JSON.parse(body)
  if (event.type !== "journal.posted" || event.data.operation !== "transfer") return
  await db.execute("INSERT INTO merchant_inbox(event_id, posting) VALUES (?,?) ON DUPLICATE KEY UPDATE event_id=merchant_inbox.event_id",
    [event.id,event.data.transaction_id])
}

async function reconcile() {
  // Retain early events. Only transition an order linked by an authenticated receipt.
  const [changed] = await db.execute<ResultSetHeader>(
    "UPDATE merchant_orders o JOIN merchant_inbox i ON o.posting=i.posting " +
    "SET o.state='posted', o.transitions=o.transitions+1 WHERE o.id=? AND o.state='pending'",[order])
  return changed.affectedRows
}

try {
  switch (process.argv[2]) {
    case "crash":
      await db.query("CREATE TABLE IF NOT EXISTS merchant_orders (id CHAR(36) PRIMARY KEY, src CHAR(36), dst CHAR(36), amount DECIMAL(18,2), currency CHAR(3), posting CHAR(36) UNIQUE, state VARCHAR(16) DEFAULT 'pending', transitions INT DEFAULT 0) ENGINE=InnoDB")
      await db.query("CREATE TABLE IF NOT EXISTS merchant_inbox (event_id CHAR(36) PRIMARY KEY, posting CHAR(36) UNIQUE) ENGINE=InnoDB")
      await db.execute("INSERT INTO merchant_orders(id,src,dst,amount,currency) VALUES (?,?,?,'10.00','NGN')",[order,order,env("DST")])
      await submit()
      process.exit(75) // simulate interruption between commit and local linkage
    case "recover": {
      const deliveries: Delivery[] = JSON.parse(readFileSync("events.json","utf8"))
      for (const delivery of deliveries) await receive(delivery)
      assert.equal(await reconcile(),0)
      const receipt = await submit()
      assert.deepEqual(await client.receipt(order),receipt)
      await db.execute("UPDATE merchant_orders SET posting=? WHERE id=? AND posting IS NULL",
        [receipt.transaction_id,order])
      assert.equal(await reconcile(),1)
      for (const delivery of deliveries) await receive(delivery)
      break
    }
    case "verify": {
      assert.equal(await reconcile(),0)
      const row = await load()
      const receipt = await client.receipt(order)
      assert.equal(row.state,"posted")
      assert.equal(row.transitions,1)
      assert.equal(row.posting,receipt.transaction_id)
      assert.equal(row.amount,receipt.amount)
      assert.equal(row.currency,receipt.currency)
      assert.equal(row.src,receipt.source_account_id)
      assert.equal(row.dst,receipt.destination_account_id)
      const settlement = {amount:"9.00", currency:"NGN"}
      const decision = settlement.amount === row.amount && settlement.currency === row.currency
        ? "matched" : "investigate"
      assert.equal(decision,"investigate")
      break
    }
    case "review": {
      // Missing provider evidence is an exception to investigate, never a new debit.
      const row = await load()
      assert.equal(row.state, "posted")
      await db.query("CREATE TABLE IF NOT EXISTS merchant_review (order_id CHAR(36) PRIMARY KEY, posting CHAR(36) UNIQUE NOT NULL, reason VARCHAR(64) NOT NULL) ENGINE=InnoDB")
      await db.execute("INSERT INTO merchant_review(order_id,posting,reason) VALUES (?,?,'provider_outcome_unknown') ON DUPLICATE KEY UPDATE order_id=merchant_review.order_id",
        [row.id,row.posting])
      const [items] = await db.execute<RowDataPacket[]>("SELECT posting, reason FROM merchant_review WHERE order_id=?", [row.id])
      assert.equal(items.length,1)
      assert.equal(items[0].posting,row.posting)
      assert.equal(items[0].reason,"provider_outcome_unknown")
      assert.equal(row.transitions,1)
      break
    }
    default: throw new Error("Expected crash, recover, verify or review")
  }
} finally {
  await db.end()
}
