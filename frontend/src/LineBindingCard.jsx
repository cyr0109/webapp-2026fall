import { useEffect, useState } from "react";
import { api } from "./api";
import { taipeiStamp } from "./format";

export default function LineBindingCard() {
  const [status, setStatus] = useState(null);
  const [busy, setBusy] = useState(false);
  const [copied, setCopied] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    let active = true;
    api("/line/status")
      .then((data) => {
        if (active) setStatus(data);
      })
      .catch((err) => {
        if (active) setError(err.message);
      });
    return () => {
      active = false;
    };
  }, []);

  async function refreshStatus() {
    setError("");
    setBusy(true);
    try {
      setStatus(await api("/line/status"));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function generateCode() {
    setError("");
    setCopied(false);
    setBusy(true);
    try {
      const res = await api("/line/bind-code", { method: "POST" });
      setStatus((prev) => ({
        ...(prev || {}),
        bound: res.bound,
        active_code: res.code,
        active_code_expires_at: res.expires_at,
      }));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function unbind() {
    setError("");
    setCopied(false);
    setBusy(true);
    try {
      setStatus(await api("/line/binding", { method: "DELETE" }));
    } catch (err) {
      setError(err.message);
    } finally {
      setBusy(false);
    }
  }

  async function copyCode() {
    if (!status?.active_code) return;
    try {
      await navigator.clipboard?.writeText(status.active_code);
      setCopied(true);
    } catch {
      setCopied(false);
    }
  }

  return (
    <section className="block">
      <div className="block-head">
        <h2 className="block-title">綁定 LINE 通知</h2>
        {status && (
          <span className="block-note">{status.bound ? "已綁定" : "未綁定"}</span>
        )}
      </div>

      {!status && !error && <p className="empty">載入 LINE 綁定狀態中</p>}

      {status?.bound ? (
        <div className="row">
          <div className="row-main">
            <span className="row-title">已綁定 LINE 官方帳號</span>
            <span className="row-meta">
              {status.line_bound_at
                ? `綁定於 ${taipeiStamp(status.line_bound_at)}`
                : "將接收新支出、結算與繳款提醒"}
            </span>
          </div>
          <div className="row-actions">
            <button type="button" className="quiet danger" disabled={busy} onClick={unbind}>
              解除綁定
            </button>
          </div>
        </div>
      ) : status ? (
        <>
          <p className="empty">
            綁定後可在 LINE 接收繳款到期、新結算與無人垃圾車班通知。
          </p>

          <div className="inline-form" style={{ marginTop: 10 }}>
            {status.active_code ? (
              <input
                readOnly
                value={status.active_code}
                onFocus={(e) => e.target.select()}
                aria-label="LINE 綁定碼"
              />
            ) : null}
            <button type="button" disabled={busy} onClick={generateCode}>
              {status.active_code ? "重新產生綁定碼" : "產生綁定碼"}
            </button>
            {status.active_code && (
              <button type="button" className="quiet" onClick={copyCode}>
                {copied ? "已複製" : "複製"}
              </button>
            )}
            <button type="button" className="quiet" disabled={busy} onClick={refreshStatus}>
              更新狀態
            </button>
          </div>

          {status.active_code && (
            <p className="empty" style={{ marginTop: 8 }}>
              請先加入 HouseMate LINE 官方帳號為好友，再把上方綁定碼傳送到聊天室即可完成綁定
              {status.active_code_expires_at
                ? `（${taipeiStamp(status.active_code_expires_at)} 前有效）。`
                : "（10 分鐘內有效）。"}
            </p>
          )}
        </>
      ) : null}

      {error && <p className="notice">{error}</p>}
    </section>
  );
}
