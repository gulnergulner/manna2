"use client";
import { useState } from "react";
import { isOlderThan, type SavedAudio } from "@/lib/saved-audio";

export type SavedEntry = SavedAudio & { label?: string; position: string; missing: boolean };
const mb = (bytes: number) => (bytes / 1e6).toFixed(1) + " MB";
const total = (entries: SavedEntry[]) => mb(entries.reduce((sum, entry) => sum + entry.size, 0));

export default function SavedAudioManager({ entries, today, disabled, onPlay, onRemove }: {
  entries: SavedEntry[];
  today: string;
  disabled: boolean;
  onPlay: (id: string) => void;
  /** Resolves to the ids that are still saved afterwards. */
  onRemove: (ids: string[]) => Promise<string[]>;
}) {
  const [picked, setPicked] = useState<string[]>([]);
  const [message, setMessage] = useState("");
  const selected = entries.filter(entry => picked.includes(entry.id));
  const all = entries.length > 0 && selected.length === entries.length;

  async function remove() {
    const missing = selected.filter(entry => entry.missing).length;
    const question = [`선택한 ${selected.length}개(${total(selected)})를 이 기기에서 삭제할까요?`];
    if (missing) question.push(`이 중 ${missing}개는 보관함에 없어서 삭제하면 다시 들을 수 없습니다.`);
    if (!window.confirm(question.join("\n"))) return;
    setMessage("");
    try {
      const left = await onRemove(selected.map(entry => entry.id));
      const removed = selected.filter(entry => !left.includes(entry.id));
      const failed = selected.length - removed.length;
      setPicked([]);
      setMessage(`${removed.length}개를 삭제해 ${total(removed)}를 비웠습니다.` + (failed ? ` ${failed}개는 삭제하지 못했습니다.` : ""));
    } catch {
      setMessage("기기에 저장한 말씀을 삭제하지 못했습니다. 다시 시도해 주세요.");
    }
  }

  return (
    <>
      {entries.length > 0 && (
        <details className="saved">
          <summary>
            <strong>기기에 저장한 말씀</strong>
            <span>{entries.length}개 · {total(entries)}</span>
          </summary>
          <div className="saved-tools">
            <label>
              <input type="checkbox" checked={all} disabled={disabled}
                onChange={() => setPicked(all ? [] : entries.map(entry => entry.id))} />
              전체 선택
            </label>
            {[7, 30].map(days => {
              const old = entries.filter(entry => isOlderThan(entry.date, days, today));
              return (
                <button key={days} type="button" disabled={disabled || !old.length} onClick={() => setPicked(old.map(entry => entry.id))}>
                  {days}일 지난 말씀 {old.length}개 선택
                </button>
              );
            })}
          </div>
          <ul>
            {entries.map(entry => (
              <li key={entry.id}>
                <input type="checkbox" aria-label={`${entry.title} 선택`} disabled={disabled}
                  checked={picked.includes(entry.id)}
                  onChange={event => setPicked(event.target.checked ? [...picked, entry.id] : picked.filter(id => id !== entry.id))} />
                <div>
                  {entry.missing ? <span>{entry.title}</span> : (
                    <button type="button" className="title-button" onClick={() => onPlay(entry.id)}>{entry.title}</button>
                  )}
                  <small>
                    {[entry.date?.replaceAll("-", ".") ?? "날짜 정보 없음", entry.label, mb(entry.size), entry.position, entry.missing && "보관함에 없음"].filter(Boolean).join(" · ")}
                  </small>
                </div>
              </li>
            ))}
          </ul>
          <button type="button" className="primary" disabled={disabled || !selected.length} onClick={() => void remove()}>
            {selected.length ? `선택한 ${selected.length}개 삭제 · ${total(selected)}` : "삭제할 말씀을 선택하세요"}
          </button>
        </details>
      )}
      <p className="saved-message" role="status">{message}</p>
    </>
  );
}
