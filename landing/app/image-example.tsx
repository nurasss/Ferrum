"use client";
import {useState} from "react";
import {ImageOff} from "lucide-react";

export function ImageExample(){
  const [visible,setVisible]=useState(false);
  return <section className="image-example section">
    <div><h2>Одно письмо, два вида</h2>
      <p>Представьте, что книжный магазин прислал открытку. Текст уже можно читать, а сама картинка хранится на сервере отправителя. Чтобы показать её, почтовому клиенту нужно отдельно запросить файл.</p>
      <p>В Ferrum мы планируем оставить решение за вами. Попробуйте открыть картинку в этом примере — здесь используется иллюстрация самого лендинга.</p>
    </div>
    <div className="sample-postcard"><div className="postcard-letter"><span>Книжная полка · Личный</span><h3>Открытка к вашему заказу</h3><p>Спасибо, что читаете с нами! Мы приготовили для вас открытку с крылатым конвертом.</p></div>
      <div id="example-image" className="picture-window">{visible?<img src="/postage.svg" alt="Синяя почтовая марка с крылатым конвертом"/>:<span><ImageOff size={22}/>Внешняя картинка скрыта</span>}</div>
      <button className="route-play" aria-controls="example-image" aria-expanded={visible} onClick={()=>setVisible(!visible)}>{visible?"Скрыть картинку":"Показать картинку"}</button>
    </div>
  </section>
}
