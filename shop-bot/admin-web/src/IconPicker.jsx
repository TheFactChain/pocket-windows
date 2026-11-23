import React, { useId, useState } from "react";
import "./icon-picker.css";

export function IconPreview({ value, icons = [], publicAssets = false }) {
  const [failedUrl, setFailedUrl] = useState("");
  if (!value) return null;
  const numeric = /^\d{1,24}$/.test(value);
  const icon = icons.find((item) => item.id === value) ||
    icons.find((item) => item.emoji?.replaceAll("\uFE0F", "") === value.replaceAll("\uFE0F", ""));
  const url = icon?.url || (publicAssets && numeric ? "/pocket-shop/v1/emoji/" + value + ".png" : "");
  if (url && url !== failedUrl) {
    return <img className="icon-preview" src={url} alt="" onError={() => setFailedUrl(url)}
      style={publicAssets ? { width: "1.1em", height: "1.1em", objectFit: "contain", verticalAlign: "text-bottom" } : undefined} />;
  }
  return <span aria-hidden="true">{icon?.emoji || (numeric ? "⭐" : value)}</span>;
}

export default function IconPicker({ value = "", icons = [], onChange, label = "Иконка" }) {
  const [search, setSearch] = useState("");
  const inputId = useId();
  const filtered = icons.filter((icon) =>
    [icon.label, icon.emoji, icon.id].some((part) =>
      String(part || "").toLowerCase().includes(search.trim().toLowerCase()),
    ),
  );

  return (
    <details className="icon-picker">
      <summary><IconPreview value={value} icons={icons} /> {label} <small>{value ? "Изменить" : "Выбрать"}</small></summary>
      <div className="icon-picker-current">
        <IconPreview value={value} icons={icons} />
        <span>{value ? "Выбрана иконка" : "Без иконки"}</span>
        <button type="button" onClick={() => onChange("")}>Убрать</button>
      </div>
      <label htmlFor={inputId}>Свой эмодзи или ID премиум-эмодзи</label>
      <input id={inputId} value={value} maxLength={40}
        onChange={(event) => onChange(event.target.value)} />
      <label>
        Поиск иконки
        <input value={search} onChange={(event) => setSearch(event.target.value)} />
      </label>
      <div className="icon-picker-grid" role="group" aria-label="Премиум-иконки">
        {filtered.map((icon) => (
          <button type="button" key={icon.id + ":" + icon.emoji} aria-label={icon.label || icon.emoji || icon.id}
            aria-pressed={value === icon.id} title={icon.label || icon.emoji}
            onClick={() => onChange(icon.id)}>
            <IconPreview value={icon.id} icons={icons} />
          </button>
        ))}
      </div>
      {filtered.length === 0 && <small>Иконки не найдены</small>}
    </details>
  );
}
