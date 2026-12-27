"use strict";
const byId = id => document.getElementById(id);
if (byId("next")) {
  // Fixed synthetic example. All amounts are kobo.
  const stages = [
    [5000,0,"Ada orders two books",byId("reason").textContent,"Reserve ₦10"],
    [5000,1000,"The shop sets aside ₦10","The order has a hold. Ada still owns ₦50, but can spend only ₦40 elsewhere. The shop can ship just one book today.","Collect ₦3"],
    [4700,700,"One book ships","The shop captures ₦3. Ada’s posted balance falls to ₦47 and the shop gains ₦3. Another ₦7 is still held, so she can spend ₦40.","Release ₦7"],
    [4700,0,"The other book is sold out","The shop releases the unused ₦7. Ada can spend ₦47 again. No refund was needed because the shop only collected ₦3.","Replay capture"],
    [4700,0,"Same receipt, no second charge","The shop repeats the ₦3 capture with its original key. SafeLedger returns the saved receipt. The wallet and the shop’s earnings stay the same.","Start over"]
  ];
  const money = amount => "₦" + (amount / 100).toFixed(2);
  function show(index) {
    const [posted,held,title,reason,next] = stages[index];
    byId("step").textContent = "0" + (index+1) + " / 05";
    byId("total").textContent = money(posted);
    byId("a").textContent = money(posted-held) + " available";
    byId("h").textContent = money(held) + " held";
    byId("available").style.width = (posted-held)/50 + "%";
    byId("held").style.width = held/50 + "%";
    byId("event").textContent = title;
    byId("reason").textContent = reason;
    byId("next").textContent = next + " →";
    byId("next").onclick = () => show((index+1)%stages.length);
    byId("prev").disabled = index===0;
    byId("prev").onclick = () => show(index-1);
  }
  show(0);
}
for (const pre of document.querySelectorAll("pre")) {
  const code = pre.querySelector("code");
  const box = document.createElement("div");
  box.className = "sample";
  const bar = document.createElement("div");
  bar.className = "row";
  bar.textContent = ({"language-sh":"Terminal","language-python":"Python","language-text":"Output"})[code.className] || "Example";
  const btn = document.createElement("button");
  btn.textContent = "Copy";
  btn.setAttribute("aria-live","polite");
  btn.onclick = async () => {
    try {
      await navigator.clipboard.writeText(code.textContent.trimEnd());
      btn.textContent = "Copied";
    } catch {
      const range = document.createRange();
      range.selectNodeContents(code);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
      btn.textContent = "Selected";
    }
    setTimeout(() => {btn.textContent="Copy";},1800);
  };
  pre.tabIndex = 0;
  pre.before(box);
  bar.append(btn);
  box.append(bar,pre);
}
