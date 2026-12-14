const upgradeSelect = document.querySelector("#upgrade-select");
const tierSelect = document.querySelector("#tier-select");
const tierOptions = [...tierSelect.querySelectorAll("input")];
const results = document.querySelector("#leaderboard-results");
const tierRows = results.querySelector("#tier-table tbody");
const categoryHeaders = results.querySelectorAll("[data-category]");
const tierLabel = results.querySelector("#tier-label");
const tierManifest = results.querySelector("#tier-manifest");
const evalProgress = document.querySelector("#eval-progress");
const contestRules = document.querySelector("#contest-rules");
const upgradeModel = document.querySelector("#upgrade-model");
const modelLink = upgradeModel.querySelector("#model-link");
const modelStatus = upgradeModel.querySelector("#model-status");
const statusMessage = document.querySelector("#leaderboard-status");

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function percentage(value) {
  return value === null ? "TBD" : `${value}%`;
}

const tierLabels = { "1k": "Small", "10k": "Medium", "100k": "Large", full: "Full" };
const count = value => value.toLocaleString("en-US");
const safeUrl = url => typeof url === "string" && url.startsWith("https://");
const practiceSource = "v4.33.1";
let compileCounts = {};

function resultCell(label, value, muted, fileCount) {
  const cell = element("td", undefined, muted ? "muted" : undefined);
  cell.setAttribute("role", "cell");
  const mobileLabel = element("span", label, "mobile-cell-label");
  mobileLabel.setAttribute("aria-hidden", "true");
  if (fileCount !== undefined) mobileLabel.append(element("small", `${fileCount} files`));
  cell.append(mobileLabel);
  if (value !== undefined) cell.append(value);
  return cell;
}

function scoreCell(label, fileCount, score, practice) {
  if (score === null && practice?.total > 0) {
    const { passed, total } = practice;
    const cell = resultCell(label, percentage(Math.round(1000 * passed / total) / 10), false, fileCount);
    cell.append(element("small", `${count(passed)}/${count(total)} · practice`, "practice-score"));
    return cell;
  }
  return resultCell(label, percentage(score), score === null, fileCount);
}

function renderProgress(progress) {
  if (!progress) return;
  if (progress.compile_counts) compileCounts = progress.compile_counts;
  const { tier, version, stage, done, total, updated_at } = progress;
  evalProgress.hidden = [tier, version, stage, done, total, updated_at].some(value => value == null);
  if (evalProgress.hidden) return;
  const tierName = tierLabels[tier.replace(/-dev$/, "")] ?? tier;
  const date = new Date(updated_at);
  const updated = Number.isNaN(date.getTime()) ? "unknown" : date.toISOString().slice(0, 16).replace("T", " ");
  const progressAmount = total > 0 ? `${Math.round(100 * done / total)}% complete` : "waiting to start";
  const check = stage.includes(version) ? stage : `${stage} on Lean ${version}`;
  evalProgress.textContent = `Practice check: ${progressAmount} · ${tierName}, ${check} · Updated ${updated} UTC`;
}

async function refreshProgress(source, renderSelection) {
  try {
    const response = await fetch(source, { cache: "no-cache" });
    if (response.ok) {
      renderProgress((await response.json()).progress);
      renderSelection();
    }
  } catch {
    // Keep the last published snapshot if the progress feed is unavailable.
  }
}

function renderRuleset({ name, description, uses_model, results: { scores, compute, report, llmCost } }, tier, practiceScores) {
  const row = element("tr");
  row.setAttribute("role", "row");
  const heading = element("th");
  heading.setAttribute("role", "rowheader");
  heading.scope = "row";
  heading.title = description;
  const modeStart = uses_model ? name.lastIndexOf(" · ") : -1;
  if (modeStart === -1) {
    heading.textContent = name;
  } else {
    heading.append(name.slice(0, modeStart), element("span", name.slice(modeStart), "ruleset-mode"));
  }
  row.append(heading);
  for (const header of categoryHeaders) {
    const { category, label } = header.dataset;
    const fileCount = header.textContent === "TBD" ? undefined : header.textContent;
    row.append(scoreCell(label, fileCount, scores[tier][category], practiceScores?.[category]));
  }
  row.append(resultCell("Compute", String(compute ?? "TBD"), compute === null));
  const reportCell = resultCell("Report");
  if (safeUrl(report)) {
    const link = element("a", "View");
    link.href = report;
    link.setAttribute("aria-label", `View report for ${name}`);
    reportCell.append(link);
  } else {
    reportCell.append("—");
    reportCell.className = "muted";
  }
  row.append(reportCell);
  if (uses_model && llmCost) {
    row.append(resultCell("LLM cost", `${llmCost.tokens.toLocaleString("en-US")} tokens · $${llmCost.usd}`));
  } else {
    row.append(resultCell("LLM cost", uses_model ? "TBD" : "—", true));
  }
  return row;
}

function renderUpgrade({ id, from, to, rules, rulesets, tiers, model }, tier) {
  upgradeSelect.value = id;
  const { files, manifest, sample, corpusCounts } = tiers.entries[tier];
  const categoryCounts = sample ?? corpusCounts;
  const fileCount = sample ? Object.values(sample).reduce((sum, value) => sum + value, 0) : files;
  const size = fileCount === null ? "file count TBD" : `${count(fileCount)} ${sample ? "practice files" : "files"}`;
  tierLabel.textContent = `${tierLabels[tier]} · ${size}`;
  tierManifest.hidden = !safeUrl(manifest);
  if (safeUrl(manifest)) {
    tierManifest.href = manifest;
  } else {
    tierManifest.removeAttribute("href");
  }
  for (const header of categoryHeaders) {
    const value = categoryCounts?.[header.dataset.category];
    header.textContent = value == null ? "TBD" : count(value);
  }
  const practiceTier = `${tier}-dev`;
  const livePractice = from === practiceSource ? compileCounts[practiceTier]?.[to] : undefined;
  tierRows.replaceChildren(...rulesets.map(row => {
    const practice = row.name === "Do nothing" ? row.results.practice?.[practiceTier] ?? livePractice : undefined;
    return renderRuleset(row, tier, practice);
  }));
  contestRules.replaceChildren(...rules.map(rule => element("li", rule)));
  upgradeModel.hidden = !model;
  if (model) {
    if (safeUrl(model.url)) {
      modelLink.href = model.url;
    } else {
      modelLink.removeAttribute("href");
    }
    modelLink.textContent = model.name;
    modelStatus.textContent = model.status;
  }
}

function setupUpgrades(upgrades) {
  const byId = new Map(upgrades.map(upgrade => [upgrade.id, upgrade]));
  upgradeSelect.replaceChildren(...upgrades.map(({ id, from, to }) => {
    const option = element("option", `Lean ${from} → ${to}`);
    option.value = id;
    return option;
  }));
  const renderFromUrl = () => {
    const params = new URL(location.href).searchParams;
    const upgrade = byId.get(params.get("upgrade")) ?? upgrades[0];
    const option = tierOptions.find(option => option.value === params.get("tier")) ?? tierOptions[0];
    option.checked = true;
    renderUpgrade(upgrade, option.value);
  };
  const select = (key, value) => {
    const url = new URL(location.href);
    url.searchParams.set(key, value);
    history.pushState(null, "", url);
    renderFromUrl();
  };
  renderFromUrl();
  upgradeSelect.disabled = false;
  tierSelect.disabled = false;
  upgradeSelect.addEventListener("change", () => select("upgrade", upgradeSelect.value));
  tierSelect.addEventListener("change", event => select("tier", event.target.value));
  window.addEventListener("popstate", renderFromUrl);
  return renderFromUrl;
}

async function loadLeaderboard() {
  statusMessage.textContent = "Loading results…";
  try {
    const response = await fetch("leaderboard.json");
    if (!response.ok) throw new Error("Could not load leaderboard");
    const { upgrades, progress, progressSource } = await response.json();
    renderProgress(progress);
    const renderSelection = setupUpgrades(upgrades);
    results.hidden = false;
    contestRules.closest("section").hidden = false;
    statusMessage.textContent = "";
    // progressSource may point at a non-main data branch on purpose (a deployment choice; see leaderboard.json).
    if (progressSource) void refreshProgress(progressSource, renderSelection);
  } catch {
    const data = element("a", "results data");
    data.href = "leaderboard.json";
    statusMessage.replaceChildren("The leaderboard couldn’t load. Try refreshing or open the ", data, ".");
  }
}

loadLeaderboard();
