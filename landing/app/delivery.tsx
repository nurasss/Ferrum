"use client";
import {useEffect,useState} from "react";
import {Mail,Server,Monitor,Play,Pause,RotateCcw,Check} from "lucide-react";

const stops=[
 {title:"У провайдера",icon:Mail},
 {title:"На сервере Ferrum",icon:Server},
 {title:"В вашей вкладке",icon:Monitor}
];
const examples=[
 {box:"Личный",sender:"Книжная полка",subject:"Ваш заказ уже в пути",recipient:"reader@example.org"},
 {box:"Рабочий",sender:"Алина Смирнова",subject:"Материалы к встрече",recipient:"team@example.org"}
];
export function Delivery(){
 const [step,setStep]=useState(0),[playing,setPlaying]=useState(false),[which,setWhich]=useState(0);
 const mail=examples[which];
 const descriptions=[
  'Отправитель пишет на '+mail.recipient+'. Сначала письмо принимает сервис, в котором находится этот ящик.',
  'По проекту Ferrum будет получать письмо с сервера провайдера. Тело письма планируется хранить в кеше по умолчанию до 30 дней.',
  'В общих входящих рядом с темой появляется метка «'+mail.box+'». Даже когда письма из двух ящиков идут вперемешку, видно, на какой адрес пришёл ответ.'
 ];
 useEffect(()=>{
  if(!playing)return;
  const timeout=window.setTimeout(()=>{if(step===1)setPlaying(false);setStep(step+1)},2700);
  return ()=>window.clearTimeout(timeout);
 },[step,playing]);
 function jump(next:number){setPlaying(false);setStep(next)}
 return <section className="delivery section" aria-labelledby="route-heading"><div className="route-heading"><div><h2 id="route-heading">Путь одного письма</h2><p>Выберите ящик и проследите, как по замыслу Ferrum письмо попадёт в общие входящие.</p></div><div className="route-switch" role="group" aria-label="Ящик для демонстрации">{examples.map((v,i)=><button key={v.box} aria-pressed={which===i} onClick={()=>{setWhich(i);jump(0)}}>{v.box}</button>)}</div></div>
 <div className="route-panel"><div className="stops"><div aria-hidden="true" className="rail"><div style={{width:step*50+"%"}}/><span className="postman" style={{left:step*50+"%"}}><Mail size={20}/></span></div>{stops.map(({title,icon:Icon},i)=><button key={title} aria-pressed={i===step} className={i<=step?"passed":""} onClick={()=>jump(i)}><span className="station-icon"><Icon size={22}/></span>{title}</button>)}</div>
 <div className="letter-card" key={which+"-"+step}><div className="sample"><span>{mail.sender}</span><strong>{mail.subject}</strong><small>{step===2?mail.box:mail.recipient}</small></div><div className="route-copy" aria-live="polite"><h3>{stops[step].title}</h3><p>{descriptions[step]}</p></div></div>
 <button className="route-play" onClick={()=>{if(playing){setPlaying(false);return}if(step===2)setStep(0);setPlaying(true)}}>{playing?<Pause size={16}/>:step===2?<RotateCcw size={16}/>:<Play size={16}/>} {playing?"Пауза":step===2?"Повторить доставку":step===1?"Продолжить доставку":"Показать доставку"}</button></div></section>
}
const choices=["Gmail","Яндекс Почта","Outlook"];
export function Combinations(){
 const [chosen,setChosen]=useState(["Gmail","Яндекс Почта"]);
 const pairs=chosen.flatMap((a,i)=>chosen.slice(i+1).map(b=>a+" + "+b));
 return <section className="pairs section"><div><h2>Какие ящики нужны вместе?</h2><p>Если Gmail нужен для личных писем, а Outlook — для рабочих, поддержка только одного сервиса оставит вторую вкладку открытой. Поэтому в анкете важен весь набор.</p><p>Попробуйте изменить выбор в примере. Ваша заявка заполняется отдельно ниже.</p></div><div className="pair-example"><h3>Пример сочетания</h3><div className="pair-controls">{choices.map(p=><button key={p} aria-pressed={chosen.includes(p)} onClick={()=>setChosen(choices.filter(x=>x===p?!chosen.includes(x):chosen.includes(x)))}>{chosen.includes(p)&&<Check size={14}/>} {p}</button>)}</div><div aria-live="polite" className="pair-result">{pairs.length?pairs.map(p=><span key={p}>{p}</span>):<p>Выберите хотя бы два сервиса, чтобы увидеть пару.</p>}</div></div></section>
}
