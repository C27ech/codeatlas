import { remaining as afterHit } from "./rules.mjs";

export class Player {
    health = 100;

    hit(damage) {
        if (damage > 0)
            this.health = afterHit(this.health, damage);
    }
}
