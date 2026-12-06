"use client";
import {useState} from "react";
import {Plus, BriefcaseBusiness, BookOpen, Layers} from "lucide-react";

const scenarios = [
 {icon:Layers, title:"Все письма за утро", text:"Вы ждёте материалы к рабочей встрече и уведомление книжного магазина. Откройте общие входящие — оба письма видны в одном списке, а метка рядом с темой показывает, в какой ящик пришло каждое.", box:"", action:"Посмотреть общие входящие"},
 {icon:BriefcaseBusiness, title:"Только рабочая почта", text:"Перед встречей выберите ящик «Рабочий». В макете останутся материалы от Алины, обновления команды и итоги созвона. Откройте тему письма, чтобы прочитать его и вернуться к обсуждению.", box:"Рабочий", action:"Показать рабочие письма"},
 {icon:BookOpen, title:"Личные дела", text:"Хотите уточнить, где заказ с книгами? Выберите «Личный» и откройте письмо «Ваш заказ уже в пути». Звёздочка добавляет письмо в избранное, чтобы позже его было проще найти.", box:"Личный", action:"Показать личные письма"}
];
export function Guide({show}:{show:(box:string)=>void}){
 const [index,setIndex]=useState(0);
 const item=scenarios[index], Icon=item.icon;
 return <section className="guide section"><h2>Один список на разные случаи</h2><div className="scenario"><div className="scenario-list" role="group" aria-label="Сценарии работы с почтой">{scenarios.map(({title,icon:I},i)=><button key={title} aria-pressed={i===index} onClick={()=>setIndex(i)}><I size={18}/>{title}</button>)}</div><div className="scenario-body" key={index}><Icon size={24}/><h3>{item.title}</h3><p>{item.text}</p><a href="#preview" onClick={()=>show(item.box)}>{item.action}</a></div></div></section>
}

const questions=[
 ["Нужен ли пароль от ящика, чтобы записаться?","Для заявки нужен только email для связи. Подключать ящик, вводить пароль или предоставлять доступ к переписке на лендинге не требуется."],
 ["Можно указать три сервиса сразу?","Да. Если вы проверяете Gmail, Яндекс Почту и Outlook, отметьте все три. Мы сохраним их в одной заявке. Так команда увидит, какие сочетания нужны одним и тем же людям."],
 ["Какие сервисы уже поддерживаются?","Сейчас прототип проверен на тестовом ящике. Варианты в анкете помогают выбрать первые интеграции. Совместимость с конкретными провайдерами предстоит проверить."],
 ["Что произойдёт после заявки?","Когда откроется набор на закрытое тестирование, команда напишет на указанный адрес. Дата старта пока не объявлена."]
];
export function Questions(){
 return <section className="questions section"><div><h2>До приглашения</h2><p>Ответы о заявке и первых интеграциях.</p></div><div>{questions.map(([q,a])=><details key={q}><summary>{q}<Plus size={18}/></summary><p>{a}</p></details>)}</div></section>
}
