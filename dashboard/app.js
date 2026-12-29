const $ = (id) => document.getElementById(id);
function dateLabel(seconds) {
  if (!seconds) return "Not available";
  return new Date(seconds * 1000).toLocaleString();
}
async function refreshStatus() {
  $("updated").textContent = "Refreshing…";
  try {
    const response = await fetch("/api/status", { cache: "no-store" });
    if (!response.ok) throw new Error("Status request failed (" + response.status + ")");
    const data = await response.json();
    $("peer-count").textContent = data.peer_count;
    $("grant-count").textContent = data.grant_count;
    $("message-count").textContent = data.unread_messages;
    const rows = $("peer-rows");
    rows.replaceChildren();
    if (!data.peers.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 4;
      td.className = "empty";
      td.textContent = "No peers registered yet. Run a bridge command from a project folder to register it.";
      tr.append(td);
      rows.append(tr);
    } else {
      for (const peer of data.peers) {
        const tr = document.createElement("tr");
        const values = [peer.name, dateLabel(peer.last_seen), peer.incoming_grants, peer.outgoing_grants];
        values.forEach((value, index) => {
          const td = document.createElement("td");
          td.textContent = value;
          if (index === 0) td.className = "peer-name";
          tr.append(td);
        });
        rows.append(tr);
      }
    }
    $("updated").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (error) {
    $("updated").textContent = error.message;
  }
}
$("refresh").addEventListener("click", refreshStatus);
refreshStatus();
