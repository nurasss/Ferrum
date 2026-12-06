import {sqliteTable,text,integer} from "drizzle-orm/sqlite-core";
export const applications=sqliteTable("applications",{email:text("email").primaryKey(),providers:text("providers").notNull(),created:integer("created").notNull(),confirmed:integer("confirmed"),token:text("token"),visitor:text("visitor")});
export const visits=sqliteTable("visits",{id:text("id").primaryKey(),created:integer("created").notNull()});
