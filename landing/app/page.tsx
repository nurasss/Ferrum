"use client";
import {ImageExample} from "./image-example";
import {Delivery,Combinations} from "./delivery";
import {Guide,Questions} from "./guide";
import {useEffect,useState} from "react";
import {Inbox,Mail,Star,Archive,Monitor,LockKeyhole,Search,ImageOff,Clock3,Check,PanelLeft,Menu,X,FlaskConical} from "lucide-react";
const messages=[
 ["Алина Смирнова","Материалы к встрече","Рабочий","10:42","Собрала заметки для обсуждения на встрече."],
 ["Книжная полка","Ваш заказ уже в пути","Личный","10:18","Мы отправили книги. Они скоро будут у вас."],
 ["Дизайн-команда","Обновления по проекту","Рабочий","09:56","Новые макеты готовы к обсуждению."],
 ["Михаил Орлов","Планы на выходные","Личный","09:31","Предлагаю в субботу прогуляться в парке."],
 ["Студия «Форма»","Итоги вчерашнего созвона","Рабочий","09:04","Прикладываю список задач на следующую неделю."]
];
const providers=["Gmail","Яндекс Почта","Mail.ru","Outlook","iCloud","Другой"];
function Brand(){return <span className="brand"><img src="/favicon.svg" alt=""/>Ferrum</span>}
export default function Home(){
 const [folder,F]=useState("Входящие"),[box,B]=useState(""),[stars,S]=useState([1]),[arch,A]=useState<number[]>([]),[open,O]=useState(-1),[menu,M]=useState(false),[selected,P]=useState<string[]>([]),[status,T]=useState(""),[visitor,V]=useState("");
 useEffect(()=>{try{const id=localStorage.getItem("ferrum-visitor")||crypto.randomUUID();localStorage.setItem("ferrum-visitor",id);V(id);fetch("/api/visit",{method:"POST",body:JSON.stringify({id})}).catch(()=>{});}catch{}},[]);
 const [query,setQuery]=useState("");
 const term=query.trim().toLocaleLowerCase("ru");
 const rows=messages.map((m,i)=>({m,i})).filter(({m,i})=>(folder==="Архив"?arch.includes(i):!arch.includes(i))&&(folder!=="Избранное"||stars.includes(i))&&(!box||m[2]===box)&&(!term||[m[0],m[1],m[4]].some(value=>value.toLocaleLowerCase("ru").includes(term))));
 useEffect(()=>{
 const observer=new IntersectionObserver(entries=>{for(const entry of entries)if(entry.isIntersecting){entry.target.classList.add("revealed");observer.unobserve(entry.target)}},{threshold:0.08});
 document.querySelectorAll(".section,.project,.invite").forEach(node=>observer.observe(node));
 return ()=>observer.disconnect();
 },[]);
 function choose(f:string,b=""){F(f);B(b);O(-1);setQuery("")}
 async function submit(e:React.FormEvent<HTMLFormElement>){e.preventDefault();const email=new FormData(e.currentTarget).get("email");T("busy");try{const r=await fetch("/api/waitlist",{method:"POST",headers:{"Content-Type":"application/json"},body:JSON.stringify({email,providers:selected,visitor})});if(!r.ok)throw Error();T("ok")}catch{T("error")}}
 return <><header><div className="wrap bar"><a href="#" aria-label="Ferrum, начало"><Brand/></a><nav className={menu?"show":""} onClick={()=>M(false)}><a href="#preview">Интерфейс</a><a href="#access">Как устроен доступ</a><a href="#project">О проекте</a></nav><a className="navcta" href="#invite">Лист ожидания</a><button className="menu" onClick={()=>M(!menu)} aria-label="Меню">{menu?<X/>:<Menu/>}</button></div></header>
 <main className="wrap"><section className="hero"><div><div className="tag"><i/>Закрытое тестирование</div><h1>Почта из разных<br/>ящиков — <em>в одном окне</em></h1><p>Мы создаём Ferrum, чтобы вы могли читать письма из нескольких ящиков в браузере и сразу видеть, на какой адрес пришло каждое.</p><a className="primary" href="#invite">Встать в лист ожидания</a></div><img className="art" src="/postage.svg" alt="Почтовая марка Ferrum с крылатым конвертом и штемпелем"/></section>
 <section id="preview"><div className="frame"><div className="chrome"><span className="lights"><i/><i/><i/></span><span className="address"><LockKeyhole size={12}/>ferrum.mail / inbox</span></div><div className="app"><aside><Brand/><div className="folders">{[[Inbox,"Входящие"],[Star,"Избранное"],[Archive,"Архив"]].map(([I,f]:any)=><button key={f} className={!box&&folder===f?"active":""} onClick={()=>choose(f)}><I size={16}/>{f}{f==="Входящие"&&<small>{5-arch.length}</small>}</button>)}</div><div className="label">Мои ящики</div>{["Личный","Рабочий"].map(b=><button key={b} className={box===b?"active":""} onClick={()=>choose("Входящие",box===b?"":b)}><span className={"boxdot "+(b==="Рабочий"?"work":"")}/>{b}</button>)}</aside>
 <div className="inbox" key={folder+box}><div className="inhead"><h2>{box||folder} <small>{rows.length}</small></h2><label className="mail-search"><Search size={15}/><input aria-label="Поиск по письмам в макете" type="search" placeholder="Поиск по письмам" value={query} onChange={e=>{setQuery(e.target.value);O(-1)}}/></label></div><div className="day">Сегодня</div>{rows.map(({m,i},order)=><div key={i+"-"+term} className="letter" style={{animationDelay:order*40+"ms"}}><div className="row"><button className={"star "+(stars.includes(i)?"lit":"")} aria-label={"Избранное: "+m[1]} aria-pressed={stars.includes(i)} onClick={()=>S(stars.includes(i)?stars.filter(x=>x!==i):[...stars,i])}><Star size={15}/></button><button className="msg" onClick={()=>O(open===i?-1:i)} aria-expanded={open===i}><b>{m[0]}</b><span>{m[1]}</span><span className={"chip "+(m[2]==="Рабочий"?"work":"")}><i/>{m[2]}</span><time>{m[3]}</time></button></div>{open===i&&<div className="details"><p>{m[4]}</p><button onClick={()=>{A(arch.includes(i)?arch.filter(x=>x!==i):[...arch,i]);O(-1)}}>{folder==="Архив"?"Вернуть во входящие":"В архив"}</button></div>}</div>)}{!rows.length&&<p className="empty">{term?"Совпадений нет. Попробуйте имя отправителя или слово из письма.":"Здесь пока нет писем"}</p>}</div></div></div><div className="caption"><Monitor size={14}/>Макет будущего интерфейса</div></section>
 <div className="search-tip"><Search size={16}/><p>Помните только часть письма? Введите «книги» в поиске над списком. Макет найдёт совпадение в тексте, даже если этого слова нет в теме. Поиск работает в выбранной папке или ящике.</p></div>
 <Guide show={box=>choose("Входящие",box)}/>
 <section id="access" className="section"><h2>Как устроен доступ</h2><p>Так мы планируем работать с почтой. Эти решения ещё предстоит проверить.</p><div className="cards">{[[LockKeyhole,"Доступ к письмам","Сервер Ferrum будет подключаться к вашему почтовому провайдеру и получать доступ к письмам."],[Clock3,"Кеш до 30 дней","По умолчанию содержимое писем будет храниться в кеше до 30 дней."],[ImageOff,"Внешние картинки","Изображения из внешних источников будут заблокированы, пока вы не разрешите их загрузить."]].map(([I,t,p]:any)=><article key={t}><I size={23}/><h3>{t}</h3><p>{p}</p></article>)}</div></section>
 <ImageExample/>
 <Delivery/>
 <section className="project" id="project"><FlaskConical/><div><h2>Состояние проекта</h2><p>Сейчас локальный прототип получает новые письма из тестового ящика и показывает их в открытой вкладке. Следующий этап — проверка на реальных почтовых сервисах.</p></div></section>
 <div className="roadmap"><article><h3>Работает локально</h3><p>Прототип получает новые сообщения из одного тестового ящика. Их можно прочитать, пока вкладка открыта.</p></article><article><h3>Предстоит проверить</h3><p>Следующий вопрос — как разные провайдеры отдают новые письма и сохраняется ли правильная метка при работе сразу с несколькими ящиками.</p></article><article><h3>Закрытое тестирование</h3><p>Из заявок команда узнает, какие сочетания проверять первыми. Когда откроется набор, приглашение придёт на контактный email.</p></article></div>
 <Combinations/>
 <Questions/>
 <section id="invite" className="invite"><div><Mail size={28}/><h2>Получить приглашение</h2><p>Оставьте email для связи с командой Ferrum.</p></div>{status==="ok"?<p role="status"><Check/> Вы в списке. Напишем на этот адрес, когда откроем набор.</p>:<form onSubmit={submit}><label htmlFor="email">Email для связи</label><input id="email" type="email" name="email" autoComplete="email" placeholder="you@example.com" required maxLength={254}/><fieldset><legend>Какие почтовые сервисы вы хотите объединить?</legend><small>Можно выбрать несколько или пропустить</small><div className="options">{providers.map(p=><label key={p}><input type="checkbox" checked={selected.includes(p)} onChange={()=>P(selected.includes(p)?selected.filter(s=>s!==p):[...selected,p])}/>{p}</label>)}</div></fieldset><button className="primary" disabled={status==="busy"}>{status==="busy"?"Отправляем…":"Встать в лист ожидания"}</button>{status==="error"&&<p role="alert">Не удалось отправить заявку. Попробуйте ещё раз.</p>}</form>}</section></main><footer className="wrap"><Brand/><span>© Ferrum</span></footer></>
}
