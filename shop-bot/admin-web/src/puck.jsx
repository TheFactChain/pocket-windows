import React from "react";
import { Render } from "@puckeditor/core";
import { IconPreview } from "./IconPicker";

export const puckConfig = {
  components: {
    Heading: {
      label: "Заголовок",
      fields: { text: { type: "text", label: "Текст" } },
      defaultProps: { text: "Добро пожаловать" },
      render: ({ text }) => <h1>{text}</h1>,
    },
    Text: {
      label: "Текст",
      fields: { text: { type: "textarea", label: "Текст" } },
      defaultProps: { text: "Расскажи о магазине" },
      render: ({ text }) => <p>{text}</p>,
    },
    Image: {
      label: "Изображение",
      fields: {
        src: { type: "text", label: "Адрес изображения" },
        alt: { type: "text", label: "Описание" },
      },
      defaultProps: { src: "", alt: "" },
      render: ({ src, alt }) =>
        src ? (
          <img
            src={src}
            alt={alt}
            style={{ maxWidth: "100%", borderRadius: 16 }}
          />
        ) : null,
    },
    Button: {
      label: "Кнопка",
      fields: {
        label: { type: "text", label: "Подпись" },
        target: { type: "text", label: "ID кнопки на схеме" },
      },
      defaultProps: { label: "Продолжить", target: "" },
      render: ({ label, target, icon }) => (
        <button type="button" data-flow-button={target}>
          <IconPreview value={icon} publicAssets />{icon ? " " : ""}{label}
        </button>
      ),
    },
    Telegram: {
      label: "Открыть товар в Telegram",
      fields: {
        label: { type: "text", label: "Подпись" },
        sku: { type: "text", label: "Код товара, можно оставить пустым" },
      },
      defaultProps: { label: "Открыть магазин", sku: "" },
      render: ({ label, sku }) => (
        <button type="button" data-telegram-sku={sku}>
          {label}
        </button>
      ),
    },
  },
};

export function ScreenRender({ data, buttons = [] }) {
  const content = data.content.map((block) => block.type === "Button" ? {
    ...block,
    props: { ...block.props, icon: buttons.find((button) => button.id === block.props.target)?.icon },
  } : block);
  return <Render config={puckConfig} data={{ ...data, content }} />;
}
